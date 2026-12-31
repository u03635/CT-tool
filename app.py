import os
from flask import Flask, render_template, request, jsonify, send_from_directory, make_response

app = Flask(__name__)
app.json.sort_keys = False

# 標準熱力學與物理常數
KCAL_PER_USRT = 3024.0
KW_PER_USRT = 3.516
KCAL_PER_KW = 860.0
GRAVITY = 9.81


def parse_float(value, default=None):
    """安全轉換浮點數，空白字串或 None 回傳預設值。"""
    if value is None or str(value).strip() == "":
        return default
    return float(value)


def parse_int(value, default=1):
    """安全轉換正整數台數，最小為 1。"""
    val = parse_float(value)
    if val is None or val < 1:
        return default
    return int(round(val))


def convert_to_kw(val, unit, hp_to_kw):
    """依可自訂之 HP 係數將馬達銘牌功率統一換算為 kW。"""
    if val is None:
        return None
    return val * hp_to_kw if str(unit).upper() == "HP" else val


def convert_head_to_m(val, unit):
    """將揚程或壓差單位統一換算為公尺水柱 (m)。"""
    if val is None:
        return None
    mapping = {
        "m": 1.0,
        "kgf/cm2": 10.0,
        "bar": 10.1972,
        "kPa": 0.101972,
    }
    return val * mapping.get(unit, 1.0)


@app.route('/')
def index():
    resp = make_response(render_template('index.html'))
    resp.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    return resp


@app.route('/manifest.json')
def manifest():
    return send_from_directory(os.path.join(app.root_path, 'static'), 'manifest.json')


@app.route('/sw.js')
def service_worker():
    resp = make_response(send_from_directory(os.path.join(app.root_path, 'static'), 'sw.js'))
    resp.headers['Content-Type'] = 'application/javascript'
    resp.headers['Cache-Control'] = 'no-cache'
    return resp


@app.route('/api/validate/tower', methods=['POST'])
def validate_tower():
    data = request.get_json(silent=True) or {}
    cfg = data.get('config', {})

    lpm_per_rt = parse_float(cfg.get('lpm_per_rt'), 12.0) or 12.0
    ct_kcal_per_rt = parse_float(cfg.get('ct_kcal_per_rt'), 3900.0) or 3900.0
    design_dt = parse_float(cfg.get('design_dt'), 5.0) or 5.0
    hp_to_kw = parse_float(cfg.get('hp_to_kw'), 0.746) or 0.746
    flow_tol = (parse_float(cfg.get('ct_flow_tol'), 20.0) or 20.0) / 100.0
    basin_limit = parse_float(cfg.get('basin_diff_limit'), 1.0) or 1.0
    pump_low_load = (parse_float(cfg.get('pump_low_load'), 30.0) or 30.0) / 100.0

    flow_mode = data.get('flow_mode', 'tower_rt')
    power_mode = data.get('power_mode', 'single')

    tower_count = parse_int(data.get('tower_count'), 1)
    pump_count = parse_int(data.get('pump_count'), 1)
    fan_count = parse_int(data.get('fan_count'), 1)

    tower_rt = parse_float(data.get('tower_rt'))
    ch_rated_rt = parse_float(data.get('ch_rated_rt'))
    ch_rated_kw = parse_float(data.get('ch_rated_kw'))

    motor_np_kw = convert_to_kw(parse_float(data.get('motor_np_val')), data.get('motor_np_unit', 'kW'), hp_to_kw)
    fan_np_kw = convert_to_kw(parse_float(data.get('fan_np_val')), data.get('fan_np_unit', 'kW'), hp_to_kw)

    flow_meas = parse_float(data.get('flow_meas'))
    pump_kw_raw = parse_float(data.get('pump_kw_meas'))
    fan_kw_raw = parse_float(data.get('fan_kw_meas'))
    chiller_meas_kw = parse_float(data.get('chiller_meas_kw'))
    head_m = convert_head_to_m(parse_float(data.get('pump_head_val')), data.get('pump_head_unit', 'm'))

    t_in = parse_float(data.get('t_in'))
    t_out = parse_float(data.get('t_out'))
    t_basin = parse_float(data.get('t_basin'))
    t_wet = parse_float(data.get('t_wet'))

    total_pump_kw = (pump_kw_raw * pump_count if power_mode == 'single' else pump_kw_raw) if pump_kw_raw is not None else None
    total_fan_kw = (fan_kw_raw * fan_count if power_mode == 'single' else fan_kw_raw) if fan_kw_raw is not None else None

    alerts = []
    metrics = {}

    temp_order_valid = not (t_in is not None and t_out is not None and t_in <= t_out)
    wet_bulb_valid = not (t_out is not None and t_wet is not None and t_out < t_wet)

    if not temp_order_valid:
        alerts.append({
            "level": "error",
            "title": "進出水溫度反轉",
            "compare": f"進水管 {t_in:.1f}°C ≤ 出水管 {t_out:.1f}°C",
            "action": "確認進出水管測點是否抄寫或量測對調，並檢查水塔風扇是否運轉。"
        })

    if not wet_bulb_valid:
        alerts.append({
            "level": "error",
            "title": "違反蒸發冷卻熱力學極限",
            "compare": f"出水管 {t_out:.1f}°C < 外氣濕球 {t_wet:.1f}°C（低於極限 {t_wet - t_out:.2f}°C）",
            "action": "將濕球測點移至水塔入風口避開濕熱排風，並核對出水溫度計校正狀態。"
        })

    if t_basin is not None and t_out is not None:
        diff = t_out - t_basin
        if abs(diff) > basin_limit:
            if not temp_order_valid:
                action = "因進出水溫度已反轉，優先確認出水管讀值是否誤抄自進水管。"
            elif diff > basin_limit:
                action = "水離槽後不會自然升溫，確認出水管測點是否誤測進水管、受日照干擾或探棒未校正。"
            else:
                action = "檢查出水管端是否混入低溫補給水、槽內短迴路或散熱死角。"
            alerts.append({
                "level": "warn",
                "title": "儲水槽與出水管溫差過大",
                "compare": f"儲水槽 {t_basin:.1f}°C vs. 出水管 {t_out:.1f}°C（差距 {abs(diff):.1f}°C > 門檻 {basin_limit:.1f}°C）",
                "action": action
            })

    # 溫度與效能指標（保留原始錯誤數值＋無效標註）
    cooling_range = (t_in - t_out) if (t_in is not None and t_out is not None) else None
    if cooling_range is not None:
        metrics['cooling_range'] = {
            "raw": round(cooling_range, 2),
            "valid": temp_order_valid and wet_bulb_valid,
            "note": "" if (temp_order_valid and wet_bulb_valid) else ("無效（進出水溫度反轉）" if not temp_order_valid else "待覆核（出水溫低於濕球溫）")
        }

    if t_out is not None and t_wet is not None:
        approach = t_out - t_wet
        metrics['approach'] = {
            "raw": round(approach, 2),
            "valid": wet_bulb_valid and temp_order_valid,
            "note": "" if (wet_bulb_valid and temp_order_valid) else ("無效（出水溫低於濕球溫）" if not wet_bulb_valid else "無效（溫度邏輯異常）")
        }

    if t_in is not None and t_out is not None and t_wet is not None:
        max_range = t_in - t_wet
        if abs(max_range) < 1e-9:
            metrics['effectiveness'] = {"raw": None, "valid": False, "note": "無法除零 ｜ 無效（進水溫等於濕球溫）"}
        else:
            eff = ((t_in - t_out) / max_range) * 100.0
            metrics['effectiveness'] = {
                "raw": round(eff, 1),
                "valid": wet_bulb_valid and temp_order_valid,
                "note": "" if (wet_bulb_valid and temp_order_valid) else ("無效（進出水溫度反轉）" if not temp_order_valid else "無效（出水溫低於濕球溫）")
            }

    # 基準流量計算（模式 A / 模式 B）
    est_flow = None
    total_design_kcal_hr = None
    if flow_mode == 'tower_rt' and tower_rt is not None and tower_rt > 0:
        est_flow = tower_rt * tower_count * lpm_per_rt
        total_design_kcal_hr = tower_rt * tower_count * ct_kcal_per_rt
    elif flow_mode == 'chiller_heat' and ch_rated_rt is not None and ch_rated_rt > 0 and ch_rated_kw is not None and ch_rated_kw >= 0 and design_dt > 0:
        single_kcal = (ch_rated_rt * KCAL_PER_USRT) + (ch_rated_kw * KCAL_PER_KW)
        total_design_kcal_hr = single_kcal * tower_count
        est_flow = total_design_kcal_hr / (60.0 * design_dt)

    if est_flow is not None:
        metrics['estimated_flow'] = round(est_flow, 1)
        if flow_meas is not None and flow_meas > 0:
            ratio = flow_meas / est_flow
            metrics['flow_ratio'] = round(ratio * 100.0, 1)
            if ratio > 1.0 + flow_tol:
                alerts.append({
                    "level": "warn",
                    "title": "循環水量偏高",
                    "compare": f"實測 {flow_meas:.1f} LPM vs. 基準 {est_flow:.1f} LPM（比值 {ratio*100:.1f}%）",
                    "action": "流速過快將縮短熱交換停留時間，檢查閥門開度、水泵選型與並聯台數。"
                })
            elif ratio < 1.0 - flow_tol:
                alerts.append({
                    "level": "warn",
                    "title": "循環水量不足",
                    "compare": f"實測 {flow_meas:.1f} LPM vs. 基準 {est_flow:.1f} LPM（比值 {ratio*100:.1f}%）",
                    "action": "流速過慢易造成散熱片佈水不均與結垢，檢查 Y 型濾網、閥門開度與泵浦狀態。"
                })

    # 實測排熱能力、CT-RT 與反推主機 USRT
    meas_ct_rt = None
    if flow_meas is not None and flow_meas > 0 and cooling_range is not None:
        q_kcal_hr = flow_meas * cooling_range * 60.0
        q_kw = q_kcal_hr / KCAL_PER_KW
        meas_ct_rt = q_kcal_hr / ct_kcal_per_rt
        if chiller_meas_kw is not None and chiller_meas_kw > 0:
            meas_usrt = (q_kcal_hr / KCAL_PER_USRT) - (chiller_meas_kw / KW_PER_USRT)
            deducted = True
        else:
            meas_usrt = q_kcal_hr / KCAL_PER_USRT
            deducted = False

        metrics['heat_rejection_kw'] = round(q_kw, 2)
        metrics['meas_ct_rt'] = round(meas_ct_rt, 2)
        metrics['meas_usrt'] = {"value": round(meas_usrt, 2), "deducted": deducted}
        if total_design_kcal_hr and total_design_kcal_hr > 0:
            metrics['heat_load_ratio'] = round((q_kcal_hr / total_design_kcal_hr) * 100.0, 1)

    # 水泵與風扇負載率、kW/RT、水力效率
    if motor_np_kw is not None and motor_np_kw > 0 and total_pump_kw is not None:
        total_rated_pump = motor_np_kw * pump_count
        pump_load = total_pump_kw / total_rated_pump
        metrics['motor_load'] = round(pump_load * 100.0, 1)
        if pump_load > 1.0:
            alerts.append({
                "level": "error",
                "title": "水泵馬達過載",
                "compare": f"總實測 {total_pump_kw:.2f} kW > 總額定 {total_rated_pump:.2f} kW（負載率 {pump_load*100:.1f}%）",
                "action": "立即核對馬達銘牌、運轉台數與電流讀值，排除過流或軸承卡滯。"
            })
        elif pump_load < pump_low_load:
            alerts.append({
                "level": "warn",
                "title": "水泵馬達極低載",
                "compare": f"負載率 {pump_load*100:.1f}% < 門檻 {pump_low_load*100:.0f}%",
                "action": "確認是否為變頻降載運轉、閥門過度關閉或泵浦吸空。"
            })

    if fan_np_kw is not None and fan_np_kw > 0 and total_fan_kw is not None:
        total_rated_fan = fan_np_kw * fan_count
        fan_load = total_fan_kw / total_rated_fan
        metrics['fan_load'] = round(fan_load * 100.0, 1)
        if fan_load > 1.0:
            alerts.append({
                "level": "error",
                "title": "水塔風扇馬達過載",
                "compare": f"總實測 {total_fan_kw:.2f} kW > 總額定 {total_rated_fan:.2f} kW（負載率 {fan_load*100:.1f}%）",
                "action": "檢查風扇皮帶張力、減速機阻力、葉片角度與運轉台數。"
            })

    if meas_ct_rt is not None and meas_ct_rt > 0 and temp_order_valid:
        if total_pump_kw is not None:
            metrics['pump_kw_per_rt'] = round(total_pump_kw / meas_ct_rt, 3)
        if total_fan_kw is not None:
            metrics['fan_kw_per_rt'] = round(total_fan_kw / meas_ct_rt, 3)
        if total_pump_kw is not None and total_fan_kw is not None:
            metrics['total_kw_per_rt'] = round((total_pump_kw + total_fan_kw) / meas_ct_rt, 3)

    if head_m is not None and head_m > 0 and flow_meas is not None and flow_meas > 0 and total_pump_kw is not None and total_pump_kw > 0:
        pw_kw = (flow_meas * head_m * GRAVITY) / 60000.0
        eta = (pw_kw / total_pump_kw) * 100.0
        metrics['pump_water_kw'] = round(pw_kw, 2)
        metrics['pump_efficiency'] = round(eta, 1)

    return jsonify({"status": "success", "alerts": alerts, "metrics": metrics})


@app.route('/api/validate/chiller', methods=['POST'])
def validate_chiller():
    data = request.get_json(silent=True) or {}
    cfg = data.get('config', {})

    design_dt = parse_float(cfg.get('design_dt'), 5.0) or 5.0
    hp_to_kw = parse_float(cfg.get('hp_to_kw'), 0.746) or 0.746
    flow_tol = (parse_float(cfg.get('chiller_flow_tol'), 10.0) or 10.0) / 100.0
    max_power = (parse_float(cfg.get('chiller_max_power'), 110.0) or 110.0) / 100.0

    side = data.get('side', 'chilled')
    rated_rt = parse_float(data.get('rated_rt'))
    rated_kw = convert_to_kw(parse_float(data.get('rated_kw_val')), data.get('rated_kw_unit', 'kW'), hp_to_kw)
    t_in = parse_float(data.get('t_in'))
    t_out = parse_float(data.get('t_out'))
    flow_meas = parse_float(data.get('flow_meas'))
    meas_kw = parse_float(data.get('meas_kw'))

    alerts = []
    metrics = {}

    if rated_rt and rated_rt > 0 and rated_kw and rated_kw > 0:
        if side == 'chilled':
            theo_flow = (rated_rt * KCAL_PER_USRT) / (60.0 * design_dt)
        else:
            theo_flow = ((rated_rt * KCAL_PER_USRT) + (rated_kw * KCAL_PER_KW)) / (60.0 * design_dt)
        metrics['theo_flow'] = round(theo_flow, 1)
        metrics['rated_kw_per_rt'] = round(rated_kw / rated_rt, 3)
        metrics['rated_cop'] = round((rated_rt * KW_PER_USRT) / rated_kw, 2)

        if flow_meas is not None and flow_meas > 0:
            flow_ratio = flow_meas / theo_flow
            metrics['flow_ratio'] = round(flow_ratio * 100.0, 1)
            if abs(flow_ratio - 1.0) > flow_tol:
                alerts.append({
                    "level": "error",
                    "title": "主機水流量超出合理容許誤差",
                    "compare": f"實測 {flow_meas:.1f} LPM vs. 理論 {theo_flow:.1f} LPM（比值 {flow_ratio*100:.1f}%，門檻 ±{flow_tol*100:.0f}%）",
                    "action": "確認超音波流量計管徑／壁厚設定、系統閥門開度與泵浦頻率。"
                })

    if rated_kw and rated_kw > 0 and meas_kw is not None:
        pwr_ratio = meas_kw / rated_kw
        metrics['power_load_ratio'] = round(pwr_ratio * 100.0, 1)
        if pwr_ratio > max_power:
            alerts.append({
                "level": "error",
                "title": "主機實測耗電超出額定上限",
                "compare": f"實測 {meas_kw:.2f} kW vs. 額定 {rated_kw:.2f} kW（負載率 {pwr_ratio*100:.1f}% > {max_power*100:.0f}%）",
                "action": "檢查電流勾表設定、主機散熱條件（冷凝溫度）與銘牌額定值。"
            })

    if t_in is not None and t_out is not None and flow_meas is not None and flow_meas > 0:
        dt = (t_in - t_out) if side == 'chilled' else (t_out - t_in)
        metrics['delta_t'] = round(dt, 2)
        if dt <= 0:
            alerts.append({
                "level": "error",
                "title": "主機進出水溫差方向異常",
                "compare": f"計算溫差 {dt:.2f}°C（進水 {t_in:.1f}°C、出水 {t_out:.1f}°C）",
                "action": "確認所選量測側（冰水側為進高出低；冷卻水側為進低出高）與溫度測點是否對調。"
            })
        raw_rt = (flow_meas * dt * 60.0) / KCAL_PER_USRT
        meas_rt = raw_rt if side == 'chilled' else (raw_rt - (meas_kw / KW_PER_USRT if meas_kw is not None else 0.0))
        metrics['meas_rt'] = round(meas_rt, 2)
        if rated_rt and rated_rt > 0:
            metrics['cooling_load_ratio'] = round((meas_rt / rated_rt) * 100.0, 1)
        if meas_rt > 0 and meas_kw and meas_kw > 0:
            metrics['meas_kw_per_rt'] = round(meas_kw / meas_rt, 3)
            metrics['meas_cop'] = round((meas_rt * KW_PER_USRT) / meas_kw, 2)

    return jsonify({"status": "success", "alerts": alerts, "metrics": metrics})


if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    app.run(host='0.0.0.0', port=port)
