import os
from flask import Flask, render_template, request, jsonify

app = Flask(__name__)
app.json.sort_keys = False


def parse_float(value, default=None):
    """安全轉換數值，空白字串或 None 皆回傳預設值，避免現場漏填單一欄位時觸發解析錯誤。"""
    if value is None or str(value).strip() == "":
        return default
    return float(value)


@app.route('/')
def index():
    return render_template('index.html')


@app.route('/validate', methods=['POST'])
def validate():
    data = request.get_json(silent=True) or {}
    results = {
        "status": "success",
        "alerts": [],
        "metrics": {},
        "lpm_per_rt": 12.0
    }

    try:
        # --- 設備設計資料 ---
        tower_rt = parse_float(data.get('tower_rt'))
        lpm_per_rt = parse_float(data.get('lpm_per_rt'), 12.0)
        motor_np_kw = parse_float(data.get('motor_np_kw'))
        fan_np_kw = parse_float(data.get('fan_np_kw'))

        # 檢核每噸基準水量設定值
        if lpm_per_rt is None or lpm_per_rt <= 0:
            results['alerts'].append("❌ 參數錯誤：每噸基準水量 (LPM/RT) 必須大於 0，系統已改以預設值 12.0 計算。")
            lpm_per_rt = 12.0
        results['lpm_per_rt'] = round(lpm_per_rt, 2)

        # --- 現場量測資料 ---
        flow_meas = parse_float(data.get('flow_meas'))
        pump_kw_meas = parse_float(data.get('pump_kw_meas'))
        fan_kw_meas = parse_float(data.get('fan_kw_meas'))
        t_in = parse_float(data.get('t_in'))
        t_out = parse_float(data.get('t_out'))
        t_basin = parse_float(data.get('t_basin'))
        t_wet = parse_float(data.get('t_wet'))

        # --- 1. 熱力學與溫度邏輯判定 ---
        temp_order_valid = True
        wet_bulb_valid = True

        # 1A. 進出水溫度順序防呆
        if t_in is not None and t_out is not None and t_in <= t_out:
            temp_order_valid = False
            results['alerts'].append(
                f"❌ 溫度錯誤：進水管溫度({t_in:.1f}°C)必須大於出水管溫度({t_out:.1f}°C)。"
                "請優先核對進出水測點是否填反，並確認水塔風扇與散熱系統處於運轉狀態。"
            )

        # 1B. 熱力學濕球極限防呆
        if t_out is not None and t_wet is not None and t_out < t_wet:
            wet_bulb_valid = False
            results['alerts'].append(
                f"❌ 熱力學錯誤：出水管溫度({t_out:.1f}°C)低於外氣濕球溫度({t_wet:.1f}°C)，違反蒸發冷卻極限。"
                "請檢查濕球測點是否位於水塔排風濕熱區，並核對出水溫度計校正狀態。"
            )

        # 1C. 儲水槽與出水管溫差判定（依溫差方向與系統狀態精準分流）
        if t_basin is not None and t_out is not None:
            diff_out_minus_basin = t_out - t_basin
            abs_diff = abs(diff_out_minus_basin)
            if abs_diff > 1.0:
                if not temp_order_valid:
                    results['alerts'].append(
                        f"⚠ 溫度警告：儲水槽水溫({t_basin:.1f}°C)與出水管水溫({t_out:.1f}°C)差異達 {abs_diff:.1f}°C。"
                        "因進／出水溫度已呈現反轉，請優先確認出水管讀值是否誤測或抄寫至進水管。"
                    )
                elif diff_out_minus_basin > 1.0:
                    results['alerts'].append(
                        f"⚠ 溫度警告：出水管水溫({t_out:.1f}°C)高於儲水槽水溫({t_basin:.1f}°C)達 {abs_diff:.1f}°C。"
                        "冷卻水離槽後不會自然升溫，請確認出水管測點是否誤測至進水管、受日照外部熱源干擾，或溫度計未校正。"
                    )
                else:
                    results['alerts'].append(
                        f"⚠ 溫度警告：儲水槽水溫({t_basin:.1f}°C)高於出水管水溫({t_out:.1f}°C)達 {abs_diff:.1f}°C。"
                        "請檢查出水管端是否混入低溫補給水、槽內水流混合不均（散熱死角／短迴路），或出水管感測器讀值偏低。"
                    )

        # --- 2. 效能指標計算（具異常阻擋與防除零機制） ---
        if t_in is not None and t_out is not None:
            if temp_order_valid:
                results['metrics']['cooling_range'] = f"{(t_in - t_out):.2f} °C"
            else:
                results['metrics']['cooling_range'] = "無效（進出水溫度反轉）"

        if t_out is not None and t_wet is not None:
            if wet_bulb_valid and temp_order_valid:
                results['metrics']['approach'] = f"{(t_out - t_wet):.2f} °C"
            else:
                results['metrics']['approach'] = "無效（溫度邏輯異常）"

        if t_in is not None and t_out is not None and t_wet is not None:
            max_range = t_in - t_wet
            if wet_bulb_valid and temp_order_valid and max_range > 0:
                effectiveness = ((t_in - t_out) / max_range) * 100.0
                results['metrics']['effectiveness'] = f"{effectiveness:.1f} %"
            else:
                results['metrics']['effectiveness'] = "無效（溫度邏輯異常）"

        # --- 3. 流量合理性判定（動態採用使用者設定之 LPM/RT） ---
        if tower_rt is not None and tower_rt > 0:
            estimated_flow = tower_rt * lpm_per_rt
            results['metrics']['estimated_flow'] = f"{estimated_flow:.1f} LPM"

            if flow_meas is not None:
                if flow_meas <= 0:
                    results['alerts'].append("❌ 流量錯誤：實際水泵流量必須大於 0。")
                else:
                    flow_ratio = flow_meas / estimated_flow
                    results['metrics']['flow_ratio'] = f"{flow_ratio * 100:.1f}%"
                    if flow_ratio > 1.20:
                        results['alerts'].append(
                            f"⚠ 流量警告：實際流量({flow_meas:.1f} LPM)超出水塔基準需求({estimated_flow:.1f} LPM) 20% 以上。"
                            "水流速過快會縮短在散熱片上的停留時間，導致熱交換不完全。"
                        )
                    elif flow_ratio < 0.80:
                        results['alerts'].append(
                            f"⚠ 流量警告：實際流量({flow_meas:.1f} LPM)低於水塔基準需求({estimated_flow:.1f} LPM) 20% 以上。"
                            "水流過慢會造成散熱片佈水不均、增加結垢風險，並降低水塔排熱能力。"
                        )

        # --- 4. 水泵耗電合理性判定 ---
        if motor_np_kw is not None and motor_np_kw > 0 and pump_kw_meas is not None:
            if pump_kw_meas < 0:
                results['alerts'].append("❌ 耗電錯誤：水泵耗電數值不可為負值。")
            else:
                motor_load = pump_kw_meas / motor_np_kw
                results['metrics']['motor_load'] = f"{motor_load * 100:.1f}%"
                if motor_load > 1.0:
                    results['alerts'].append(
                        f"❌ 耗電錯誤：水泵馬達過載 (負載率 {motor_load * 100:.1f}% > 100%)。"
                        "實際耗電不可高於馬達銘牌額定功率。"
                    )
                elif motor_load < 0.3:
                    results['alerts'].append(
                        f"⚠ 耗電警告：水泵負載率極低 ({motor_load * 100:.1f}% < 30%)。"
                        "請確認系統閥門開度、濾網狀態，並檢查泵浦是否吸空或偏離運轉點。"
                    )

        # --- 5. 水塔風扇耗電合理性判定 ---
        if fan_np_kw is not None and fan_np_kw > 0 and fan_kw_meas is not None:
            if fan_kw_meas < 0:
                results['alerts'].append("❌ 耗電錯誤：風扇耗電數值不可為負值。")
            else:
                fan_load = fan_kw_meas / fan_np_kw
                results['metrics']['fan_load'] = f"{fan_load * 100:.1f}%"
                if fan_load > 1.0:
                    results['alerts'].append(
                        f"❌ 耗電錯誤：風扇馬達過載 (負載率 {fan_load * 100:.1f}% > 100%)。"
                        "請檢查皮帶張力、軸承阻力與葉片角度設定。"
                    )

        if not results['alerts']:
            results['alerts'].append("✅ 所有量測數據均符合設備設計與熱力學合理性。")

    except ValueError:
        results['status'] = "error"
        results['alerts'].append("❌ 資料解析錯誤：請確認輸入欄位均為有效數字。")

    return jsonify(results)


if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    app.run(host='0.0.0.0', port=port)
