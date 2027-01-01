#!/usr/bin/env python3
"""
おひさま沸き上げ（エコキュート）を、ホームパネルのサーバー（Proxmox の LXC・192.168.1.46）で動かす。
スマートフォンやタブレットが無くても、毎日の設定と昼の沸き増しを続ける。

・毎日決まった時刻（初期値 20 時）に翌日の天気予報（Open-Meteo。キー不要）を見て、
  晴れならエコキュートの「エネルギーシフト」に参加させ、夜の沸き上げを昼にずらす。晴れでなければ参加をやめる。
  1項目ずつ設定して読み直し、失敗したら 10 分ごとにやり直す。朝 7 時にも設定が残っているか確かめる。
・昼の時間帯はスマートメーター（ECHONET Lite）の瞬時電力を 15 秒ごとに読み、
  売電が続けば沸き増し（B0=0x42）、電気を買い始めたら自動（B0=0x41）に戻す。
・エコキュートとスマートメーターとは ECHONET Lite（UDP 3610）で直接やりとりする。
・画面（Android 版・iPad 版）からは /solar-api/ で状態を見たり設定を変えたりする（家の中のネットワークからだけ）。

標準ライブラリだけで動く。設定：/var/lib/homepanel-solar/config.json　状態：/var/lib/homepanel-solar/state.json
"""
import hashlib
import html
import ipaddress
import secrets
import re
import json
import os
import socket
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# 時刻はすべて日本時間（1日の切り替わりも日本時間の 0:00）
os.environ["TZ"] = "Asia/Tokyo"
time.tzset()
# 作るファイルは、このサービスだけが読めるようにする（設定に AiSEG2 のパスワードや鍵が入るため）
os.umask(0o077)

DIR = os.environ.get("SOLAR_DIR", "/var/lib/homepanel-solar")
CONF_PATH = os.path.join(DIR, "config.json")
STATE_PATH = os.path.join(DIR, "state.json")
ENERGY_PATH = os.path.join(DIR, "energy.json")
PORT = 3610
MCAST = "224.0.23.0"
API_PORT = int(os.environ.get("SOLAR_API_PORT", "8098"))

DEFAULT_CONF = {
    "enabled": False,
    "eco_ip": "", "eco_eoj": "026B01",      # エコキュート
    "meter_ip": "", "meter_eoj": "028801",  # スマートメーター（0288）または分電盤の電力計測（0287）
    "start_hour": 10, "end_hour": 15,       # 昼に沸かす時間帯
    "threshold_w": 1200,                    # 沸き増しを始める売電（W）
    "stop_buy_w": 300,                      # 沸き増し中、この量を超えて買い始めたら戻す（W）
    "plan_hour": 20,                        # 毎日の設定をする時刻
    "shift": True,                          # 晴れの日は夜の沸き上げを昼にずらす
    # 夜の沸き上げの減らし方：auto（エネルギーシフト→タンクの運転モード）/ stop（このサーバーが夜の沸き上げを手動で止める）
    "night_method": "auto",
    "stop_min_pct": 50,                     # 夜に止めるのは、残りのお湯がこれ以上のとき（%）
    "safety_hour": 4, "safety_pct": 30,     # 夜中に残りがこれより減ったら、止めるのをやめて夜に沸かす
    "ensure_pct": 60,                       # 昼の時間帯の終わる2時間前に、残りがこれより少なければ売電が無くても沸かす
    "lat": None, "lon": None,               # 天気予報の場所（Home Assistant の自宅の位置を画面から送る）
    # AiSEG2（Panasonic の HEMS）から、いまの発電・消費を読む（スマートメーターの代わり。こちらが優先）
    "aiseg_url": "", "aiseg_user": "aiseg", "aiseg_password": "",
    # AiSEG2 の回路のいまの電力（100V の回路）を Home Assistant のセンサー（sensor.hp_aiseg_〇〇・W）として送る。
    # スケジュール・オートメーションの「消費電力の条件」で回路を選べるようにするため
    "aiseg_to_ha": True,
    "night_heat_pct": 50,                   # 「夜は止める」：夜はこの残量（%）まで沸かしたら止める（hot_auto のときは自動で決める）
    # お湯の量を過去の使用量から自動で決める：夕方 prep_hour 時までに「夜（prep_hour〜night_start_hour 時）に使う予想＋余裕」を用意し、
    # 「夜は止める」の夜に沸かす量も「翌朝（0時〜昼の沸き上げの始まり）に使う予想＋余裕」にする
    # 昼に電気が余っていれば、今夜の分だけでなく翌日1日分まで先に沸かしておく（その分、夜の沸き上げが減る）
    "hot_store_tomorrow": True,
    "hot_auto": False, "hot_margin_l": 50, "prep_hour": 17, "night_start_hour": 23,
    "heat_rate_lph": 0,                     # 沸き上げの速さ（L/時）。0 なら記録から求める
    # 多めにお湯が必要な日：[{date: "YYYY-MM-DD", liters, part: evening（夕方〜夜）/ morning（朝）, note}]
    "hot_extra": [],
    # 買電が多いときはお湯を沸かさない：買電が guard_kw 以上（0 なら「30分の電力」の注意の値、それも無ければ 3kW）か、
    # 30分の電力が注意の値を超えそうなときは、沸き上げを一時停止し、下がったら元に戻す
    # リモコンやメーカーのアプリで沸き上げの設定が変えられたら、そちらを優先する（このサーバーの自動の沸き上げを休む）
    "respect_external": True,
    # お湯の残りを、この量（L）より減らさないようにする（0＝使わない）
    "hot_min_l": 100,
    "heat_guard": True, "heat_guard_kw": 0,
    # 夜の沸き上げを、できるだけ遅く（朝に近く）する：沸かしたお湯は外気との温度差に比例して冷めるので、
    # 冷める分と、その時刻の電気料金・外気温での効率（COP）から、いちばん安く済む開始時刻を選ぶ（「夜は止める」の方式のとき）
    "night_late": True, "night_end_hour": 7,
    "tank_temp": 65,                        # 沸き上げの温度（℃）。自動で読めないとき・自動をやめたときに使う
    "tank_temp_auto": True,
    "bath_early": True,                     # 夕方の時刻より前に湯はりをしたら、そのお湯は夕方に残す量から差し引く                 # 沸き上げの温度をエコキュートから読む（沸き上げ湯温設定値 0xB3）
    "tank_loss_w_per_k": 1.0,               # タンクの冷めやすさ（外気との温度差1℃あたりの熱の逃げ方・W）
    "night_late_tol_yen": 1.0,
    # 気温による、お湯の使い方・冷めて減る量を学び、翌日の気温の予報で沸かす量の予想を直す
    "hot_temp_learn": True,              # いちばん安い時刻との差がこの円以内なら、できるだけ遅い時刻を選ぶ
    # ECHONET Lite の機器（Android 版が見つけたもの）：[{id: "climate.el_…", name, room}]。iPad 版の自動化の画面で選べるようにする
    "el_devices": [],
    # ECHONET Lite のエアコンに数分ごとに「名乗って」と頼む（読み取りだけ。運転は変えない）。
    # 全員あての呼びかけを聞き逃すエアコンが、Home Assistant（HEMS Echonet Lite）の一覧から消えたままになるのを防ぐ
    "el_rescue": True, "el_rescue_min": 3, "el_rescue_ips": [], "el_rescue_all": False, "el_rescue_repeat": 1,
    # Android 版が知っている ECHONET Lite のエアコンの IP（アプリが自動で送る）
    "el_known_ips": [],
    # 「機器を直接つなぐ」（ECHONET Lite）の設定を、家のすべての Android 版で同じにするための置き場所：
    # {at, by, enabled, manual_ips, links, devices}（devices はアプリが保存している機器の一覧。大きいので /status には入れない）
    "el_shared": {},
    # 外出先からの操作（はじめはオフ）：Home Assistant 経由の合図を受けて、選んだ機器だけをこのサーバーが動かす。
    # remote_devices：[{id: "climate.el_…", name}]、remote_eco：エコキュートの沸き増し・停止
    "remote_enabled": False, "remote_devices": [], "remote_eco": False,
    "ha_url": "http://192.168.1.45:8123", "ha_token": "",   # エアコンの自動温度調整で使う Home Assistant
    "climate_enabled": False,               # 自動温度調整の全体のオン/オフ
    "climate_rules": [],                    # [{entity, enabled, min, max, source, cool, heat, off}]
    # 電気料金：電力会社のプラン（tariffs.json の plan id、または custom）と契約の大きさ（A・kVA・kW）
    "tariff_plan": "", "tariff_contract": 30,
    "tariff_fuel": 0.0,                     # 燃料費調整額（円/kWh。毎月の検針票の値。マイナスもある）
    "tariff_sell": 0.0,                     # 売電の単価（円/kWh）
    "tariff_custom": {},                    # 自分で入力：{basic, day_rate, night_rate, night_start, night_end}
    "tariff_discounts": [],                 # 使う割引（プランの discounts の id。例：電化割引）
    "power_devices": [],                    # 消費電力を直接読む機器（エアコンなど）：[{ip, eoj, name}]
    # 日射量の予報から発電量を予想するための、太陽光パネルの情報
    "pv_kw": 0,                             # パネルの容量（kW）。0 なら記録から推定
    "pv_tilt": 30, "pv_azimuth": 0,         # 傾き（度）・向き（0＝南、-90＝東、90＝西）
    "solar_need_kwh": 0,                    # 昼に沸かすのに必要な余剰（kWh）。0 なら記録（エコキュートの1日の使用量）から決める
    # 留守（外出・旅行）：この時刻まで沸き上げを止める。reheat_hours 時間前から沸かし始める
    "away_until": 0, "away_reheat_hours": 6,
    # まとめて操作のボタン：[{id, name, icon, action: on/off, entities: [...]}]
    "groups": [],
    # 30分ごとの電力（デマンド）の見張り：対象（use＝使った電気 / buy＝買った電気）、上限（0 なら直近12か月の最大）、余裕（kW）、通知先（Home Assistant の notify）
    "demand_target": "buy", "demand_limit_kw": 0, "demand_margin_kw": 0.5, "demand_notify": [], "demand_enabled": False,
    # ---- 自給率を上げる（どれもオプション。初めはオフ） ----
    # ホーム画面に今日の自給率と目標を出す
    "ss_show": False, "ss_target_pct": 50,
    # 昼に売電が続いたら「いま使うとお得」と知らせる（kW 以上が min 分続いたら。from〜to 時のあいだ・2時間に1回まで）。知らせる先は電力の見張りと同じ
    "ss_notify": False, "ss_notify_kw": 1.5, "ss_notify_min": 10, "ss_notify_from": 9, "ss_notify_to": 15,
    # 昼の余剰でエアコンを先に動かす：動いているエアコンだけ、冷房は offset℃下げ・暖房は上げる。買電になったら元に戻す
    "ss_aircon": False, "ss_aircon_entities": [], "ss_aircon_kw": 1.0, "ss_aircon_offset": 1.0, "ss_aircon_from": 10, "ss_aircon_to": 16,
    # 余剰で動かす機器（電気自動車の充電・蓄電池の充電など）：[{entity, name, on_kw, off_kw}]。売電が on_kw 以上で入れ、買電が off_kw を超えたら切る
    "ss_loads": False, "ss_loads_items": [], "ss_loads_min": 10, "ss_loads_from": 9, "ss_loads_to": 16,
    # くもりの日も、昼に沸かせる見込みの分だけ夜の沸き上げを減らす（「夜は止める」方式のとき）
    "ss_partial": False,
    # つけっぱなしのお知らせ：[{entity, name, hours}]。決めた時間より長く続けて動いていたら、スマートフォンに知らせる（知らせる先は電力の見張りと同じ）
    "run_alerts": [],
    # 目標の時刻に、目標の温度に（電気代がいちばん安くなるように、つける時刻と温度を決める）：[{id, entity, time, temp, mode, days, early_min, adjust, power_kw, source, notify, enabled}]
    "precond_rules": [],
}
SECRET_CONF = {"aiseg_password", "ha_token"}

EPC_NAME = {0xB0: "沸き上げ自動設定", 0xC0: "昼間沸き増し許可", 0xC7: "エネルギーシフト参加", 0xC9: "エネルギーシフト回数", 0xCA: "昼間沸き上げシフト時刻",
            0xB6: "タンク運転モード"}
# 調べるだけの項目（設定はしない）
DIAG_EPCS = [0xB0, 0xB2, 0xB3, 0xB4, 0xB5, 0xB6, 0xC0, 0xC7, 0xC8, 0xC9, 0xCA, 0xE1, 0xE2]
DIAG_NAME = {**EPC_NAME, **{0xB2: "沸き上げ中の状態", 0xB3: "沸き上げ湯温", 0xB4: "手動沸き上げ停止日数", 0xB5: "手動沸き上げ停止（時間）",
                              0xC8: "沸き上げ開始の基準時刻", 0xE1: "残りのお湯の量", 0xE2: "タンクの容量"}}
TANK_MODE = {0x41: "標準", 0x42: "節約", 0x43: "多め"}
SAFE_SET = set(EPC_NAME)

lock = threading.RLock()


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def save_json(path, data):
    """書きかけで電源が切れても壊れないよう、一時ファイルに書いて fsync してから置き換える。root とこのサービスだけが読める（0600）"""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    try:
        d = os.open(os.path.dirname(path) or ".", os.O_RDONLY)
        os.fsync(d)
        os.close(d)
    except Exception:
        pass


conf = dict(DEFAULT_CONF, **load_json(CONF_PATH, {}))
# 30分ごとの電力の見張りは「買った電気」が基本（前の版で「使った電気」のまま保存された設定を、1回だけ直す）
if not conf.get("demand_target_v2"):
    conf["demand_target"] = "buy"
    conf["demand_target_v2"] = True
    save_json(CONF_PATH, conf)
state = dict({"plan": None, "log": [], "status": "準備中", "history": [], "eco": {}, "by_us": False}, **load_json(STATE_PATH, {}))
state["history"] = []  # グラフは起動しなおすと空から
SAVE_KEYS = ("plan", "log", "by_us", "shift_unsupported", "tank_by_us", "night_stop", "night_pending", "night_resume", "night_heat", "override", "ext", "min_heat")


def log(msg):
    line = datetime.now().strftime("%m/%d %H:%M") + "　" + msg
    print(line, flush=True)
    with lock:
        state["log"] = ([line] + state["log"])[:80]
        save_json(STATE_PATH, {k: state.get(k) for k in SAVE_KEYS})


# ================= ECHONET Lite =================

def eoj_bytes(hexstr):
    return bytes.fromhex(hexstr)


class Echonet:
    def __init__(self):
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("0.0.0.0", PORT))
        self.sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 1)
        try:
            mreq = struct.pack("4s4s", socket.inet_aton(MCAST), socket.inet_aton("0.0.0.0"))
            self.sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
        except OSError as e:
            print("マルチキャストに参加できません:", e, flush=True)
        self.tid = 1
        self.waiting = {}
        self.sink = None
        threading.Thread(target=self._recv, daemon=True).start()

    def _recv(self):
        while True:
            try:
                data, addr = self.sock.recvfrom(1500)
            except OSError:
                time.sleep(1)
                continue
            f = self.decode(data)
            if not f:
                continue
            if self.sink:
                try:
                    self.sink(addr[0], f)
                except Exception:
                    pass
            w = self.waiting.get(f["tid"])
            if w and w["ip"] == addr[0]:
                w["frame"] = f
                w["ev"].set()

    @staticmethod
    def decode(b):
        if len(b) < 12 or b[0] != 0x10 or b[1] != 0x81:
            return None
        f = {"tid": (b[2] << 8) | b[3], "seoj": b[4:7].hex().upper(), "deoj": b[7:10].hex().upper(), "esv": b[10], "props": []}
        i, n = 12, b[11]
        for _ in range(n):
            if i + 2 > len(b):
                break
            epc, pdc = b[i], b[i + 1]
            f["props"].append((epc, b[i + 2:i + 2 + pdc]))
            i += 2 + pdc
        return f

    def send(self, ip, deoj, esv, props, tid=None):
        if tid is None:
            self.tid = (self.tid + 1) & 0xFFFF
            tid = self.tid
        body = bytes([0x10, 0x81, tid >> 8, tid & 0xFF]) + bytes.fromhex("05FF01") + eoj_bytes(deoj) + bytes([esv, len(props)])
        for epc, edt in props:
            body += bytes([epc, len(edt)]) + edt
        self.sock.sendto(body, (ip, PORT))
        return tid

    def request(self, ip, deoj, esv, props, timeout=3.0):
        self.tid = (self.tid + 1) & 0xFFFF
        tid = self.tid
        w = {"ip": ip, "ev": threading.Event(), "frame": None}
        self.waiting[tid] = w
        try:
            self.send(ip, deoj, esv, props, tid)
            w["ev"].wait(timeout)
            return w["frame"]
        except OSError:
            return None
        finally:
            self.waiting.pop(tid, None)

    def get(self, ip, deoj, epcs, timeout=3.0):
        f = self.request(ip, deoj, 0x62, [(e, b"") for e in epcs], timeout)
        if not f:
            return None
        return {epc: edt for epc, edt in f["props"] if edt}

    def setc(self, ip, deoj, epc, edt):
        """1項目だけ設定する。成功なら None、失敗なら理由。
        エコキュートは返事が遅い機種があるので長めに待ち、2回まで送る。それでも返事がなければ
        返事のいらない設定（SetI）で送り、読み直して変わったかで確かめる。"""
        for _ in range(2):
            f = self.request(ip, deoj, 0x61, [(epc, edt)], timeout=8)
            if f:
                return f"値（{edt.hex().upper()}）を受け付けませんでした" if f["esv"] == 0x51 else None
        print(f"{ip} が {epc:02X} の設定に返事をしないため、返事のいらない設定で送ります", flush=True)
        f = self.request(ip, deoj, 0x60, [(epc, edt)], timeout=2)
        if f and f["esv"] == 0x50:
            return f"値（{edt.hex().upper()}）を受け付けませんでした"
        time.sleep(2)
        v = self.get(ip, deoj, [epc], timeout=8)
        if v is None or epc not in v:
            return f"返事がありません（{ip}）。エコキュートの通信アダプターの電源・Wi-Fi を確認してください"
        if v[epc] == edt:
            return None
        return f"設定が反映されませんでした（エコキュートの値：{v[epc].hex().upper()}）"

    def discover(self, seconds=4.0):
        """家の中の ECHONET Lite 機器を探す（マルチキャストと、同じネットワークの全アドレスへの問い合わせ）"""
        found = {}

        def sink(ip, f):
            if f["seoj"].startswith("0EF0"):
                for epc, edt in f["props"]:
                    if epc in (0xD6, 0xD5) and edt:
                        for k in range(edt[0]):
                            e = edt[1 + 3 * k:4 + 3 * k]
                            if len(e) == 3:
                                found.setdefault(ip, set()).add(e.hex().upper())
        self.sink = sink
        try:
            self.send(MCAST, "0EF001", 0x62, [(0xD6, b"")])
            me = local_ip()
            if me:
                net = ipaddress.ip_network(me + "/24", strict=False)
                for h in net.hosts():
                    if str(h) != me:
                        try:
                            self.send(str(h), "0EF001", 0x62, [(0xD6, b"")])
                        except OSError:
                            pass
            time.sleep(seconds)
        finally:
            self.sink = None
        return [{"ip": ip, "eojs": sorted(v)} for ip, v in sorted(found.items(), key=lambda x: int(x[0].split(".")[-1]))]


def local_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("192.168.1.1", 9))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return None


def prop_map(edt):
    if not edt:
        return set()
    n = edt[0]
    if n < 16:
        return set(edt[1:1 + n])
    out = set()
    for i in range(16):
        if 1 + i >= len(edt):
            break
        for bit in range(8):
            if edt[1 + i] & (1 << bit):
                out.add(0x80 + bit * 0x10 + i)
    return out


el = None


# ================= 天気予報 =================

# ---- 日射量の予報から、昼の時間帯の発電量と余る電気を予想する ----
# 気象庁のモデル（JMA）・ECMWF・GFS の3つの予報を重み付きで平均し、
# 実際の発電量（AiSEG2 の記録）と予報の日射量の比から、この家のパネルの「日射量→発電量」の係数を学習する。
FC_MODELS = [("jma_seamless", 0.5), ("ecmwf_ifs025", 0.3), ("gfs_seamless", 0.2)]


def _om_hourly(lat, lon, past_days, forecast_days):
    q = {"latitude": lat, "longitude": lon, "timezone": "Asia/Tokyo", "past_days": past_days, "forecast_days": forecast_days,
         "hourly": "global_tilted_irradiance,shortwave_radiation,cloud_cover",
         "tilt": conf.get("pv_tilt", 30), "azimuth": conf.get("pv_azimuth", 0),
         "models": ",".join(m for m, _ in FC_MODELS)}
    with urllib.request.urlopen("https://api.open-meteo.com/v1/forecast?" + urllib.parse.urlencode(q), timeout=25) as r:
        return json.load(r).get("hourly") or {}


def _irr_by_day(h, hours_range):
    """日付 → {model: 窓の時間の日射量（kWh/m²）}"""
    times = h.get("time") or []
    out = {}
    for m, _ in FC_MODELS:
        vals = h.get(f"global_tilted_irradiance_{m}") or h.get(f"shortwave_radiation_{m}")
        if vals is None and len(FC_MODELS) and m == FC_MODELS[0][0]:
            vals = h.get("global_tilted_irradiance") or h.get("shortwave_radiation")
        if not vals:
            continue
        for t, v in zip(times, vals):
            if v is None:
                continue
            d, hh = t[:10], int(t[11:13])
            if hours_range is None or hours_range[0] <= hh < hours_range[1]:
                out.setdefault(d, {}).setdefault(m, 0.0)
                out[d][m] += float(v) / 1000.0
    return out


def _blend(per_model):
    """重み付きの平均と、いちばん少ない予報（控えめに見るため）"""
    w = {m: wt for m, wt in FC_MODELS}
    tot = sum(w[m] for m in per_model)
    if not tot:
        return None, None
    mean = sum(per_model[m] * w[m] for m in per_model) / tot
    return mean, min(per_model.values())


def pv_factor():
    """日射量（kWh/m²）1 あたりの発電量（kWh）。過去の実績と、その日の日射量（予報モデルの値）から学習する"""
    with lock:
        days = dict(energy.get("days", {}))
    ratios = []
    for d, v in sorted(days.items())[-30:]:
        irr, gen = v.get("irr_day"), v.get("gen_kwh")
        if irr and gen and irr > 1.0:
            ratios.append(gen / irr)
    if len(ratios) >= 3:
        ratios.sort()
        return ratios[len(ratios) // 2], f"過去{len(ratios)}日の実績から学習"
    kw = float(conf.get("pv_kw") or 0)
    if kw <= 0:
        # 記録の中でいちばん大きい1時間の発電量から、パネルの容量を推定（晴れた昼の1時間でおよそ容量の75%）
        with lock:
            mx = max((float(v.get("gen") or 0) for v in energy.get("hours", {}).values()), default=0.0) / 1000
        kw = mx / 0.75 if mx > 0.5 else 5.0
    return kw * 0.8, f"パネル{kw:.1f}kW から計算"


def update_irr_history():
    """過去の日の日射量（予報モデルの値）と実際の発電量を日ごとに記録する（学習と、予報の当たり具合の確認用）"""
    lat, lon = conf.get("lat"), conf.get("lon")
    if lat is None or lon is None:
        return
    h = _om_hourly(lat, lon, 31, 1)
    per = _irr_by_day(h, None)
    with lock:
        days = energy.setdefault("days", {})
        for d, pm in per.items():
            if d >= date.today().isoformat():
                continue
            mean, _ = _blend(pm)
            gen = sum(float(v.get("gen") or 0) for k, v in energy["hours"].items() if k.startswith(d)) / 1000
            day = days.setdefault(d, {})
            if mean is not None:
                day["irr_day"] = round(mean, 3)
            if gen > 0 and not day.get("gen_from_aiseg"):
                day["gen_kwh"] = round(gen, 2)


def need_kwh():
    """昼に沸かすのに必要な余剰（kWh）。設定が無ければ、AiSEG2 の記録のエコキュートの1日の使用量の平均"""
    v = float(conf.get("solar_need_kwh") or 0)
    if v > 0:
        return v, "設定した値"
    with lock:
        vals = [float((d.get("circuits_kwh") or {}).get("エコキュート") or 0) for _, d in sorted(energy.get("days", {}).items())[-8:-1]]
    vals = [x for x in vals if x > 0.3]
    if vals:
        return round(sum(vals) / len(vals), 2), f"エコキュートの直近{len(vals)}日の平均"
    return 3.0, "目安"


def forecast_solar(day):
    """その日の、昼の時間帯（沸かす時間帯）の発電と余る電気の予想。晴れ扱いにするかと、説明の文を返す"""
    lat, lon = conf.get("lat"), conf.get("lon")
    if lat is None or lon is None:
        raise RuntimeError("天気予報の場所が設定されていません（アプリの「おひさま沸き上げ」から、サーバーに自宅の位置を送ってください）")
    try:
        update_irr_history()
    except Exception as e:
        print("日射量の記録でエラー:", e, flush=True)
    sh, eh = int(conf["start_hour"]), int(conf["end_hour"])
    h = _om_hourly(lat, lon, 0, 3)
    win = _irr_by_day(h, (sh, eh)).get(day.isoformat()) or {}
    allday = _irr_by_day(h, None).get(day.isoformat()) or {}
    mean, low = _blend(win)
    if mean is None:
        raise RuntimeError("日射量の予報がありません")
    k, how = pv_factor()
    # 控えめな見込み：平均とモデルの中でいちばん少ない予報の間
    irr = 0.7 * mean + 0.3 * low
    gen = k * irr
    # 昼の時間帯にふだん使う電気（直近7日の平均）
    with lock:
        uses = {}
        for kk, v in energy["hours"].items():
            hh = int(kk[11:13])
            if sh <= hh < eh:
                uses[kk[:10]] = uses.get(kk[:10], 0.0) + float(v.get("use") or 0) / 1000
    recent = [v for d, v in sorted(uses.items())[-8:] if d != date.today().isoformat()][-7:]
    use = sum(recent) / len(recent) if recent else 1.5
    surplus = max(0.0, gen - use)
    need, need_how = need_kwh()
    sunny = surplus >= need
    spread = (max(win.values()) - min(win.values())) / mean if mean > 0 and len(win) > 1 else 0
    all_mean, _ = _blend(allday)
    with lock:
        energy.setdefault("days", {}).setdefault(day.isoformat(), {}).update(
            pv_fc_kwh=round(k * (all_mean or 0), 2), pv_fc_window_kwh=round(gen, 2), pv_fc_surplus_kwh=round(surplus, 2))
    note = (f"（{sh}〜{eh}時の予想：発電 {gen:.1f}kWh・ふだんの使用 {use:.1f}kWh・余り {surplus:.1f}kWh／沸かすのに必要 {need:.1f}kWh"
            f"{'・予報のばらつき大' if spread > 0.4 else ''}）")
    return sunny, {"note": note, "gen": gen, "surplus": surplus, "need": need, "factor": k, "factor_how": how, "need_how": need_how,
                   "models": {m: round(v, 2) for m, v in win.items()}, "spread": round(spread, 2)}


def forecast_sunny(day):
    lat, lon = conf.get("lat"), conf.get("lon")
    if lat is None or lon is None:
        raise RuntimeError("天気予報の場所が設定されていません（アプリの「おひさま沸き上げ」から、サーバーに自宅の位置を送ってください）")
    q = urllib.parse.urlencode({"latitude": lat, "longitude": lon, "daily": "weather_code,precipitation_probability_max",
                                "timezone": "Asia/Tokyo", "forecast_days": 3})
    with urllib.request.urlopen("https://api.open-meteo.com/v1/forecast?" + q, timeout=20) as r:
        j = json.load(r)
    days = j.get("daily", {}).get("time", [])
    codes = j.get("daily", {}).get("weather_code", [])
    for d, c in zip(days, codes):
        if d == day.isoformat():
            # 0 快晴 / 1 晴れ / 2 晴れ時々くもり → 晴れ扱い
            return c in (0, 1, 2), c
    raise RuntimeError(f"{day} の天気予報がありません")


# ================= おひさま沸き上げ =================

eco_caps = {"set": None}
heat_temp_state = {"value": None, "at": 0, "tried": 0, "error": None}


def tank_temp_eff():
    """冷める量などの計算に使う沸き上げの温度（℃）と、どこから来たか。
    自動のとき、エコキュートから読めた値（1日以内）を使う。読めなければ設定の値"""
    ht = heat_temp_state
    if conf.get("tank_temp_auto", True) and ht.get("value") is not None and time.time() - ht.get("at", 0) < 86400:
        return float(ht["value"]), "エコキュートから"
    return float(conf.get("tank_temp") or 65), "設定" if not conf.get("tank_temp_auto", True) else "設定（エコキュートから読めないため）"


# ================= リモコン・メーカーのアプリでの設定を優先する =================
# このサーバーがエコキュートに送った値を覚えておき、読んだ値が「前に読んだ値」とも「送った値」とも違えば、外から変えられたとみなす。
# 変えられたら、自動の沸き上げ（昼の沸き増し・夕方の準備・夜の沸き上げ・買電での一時停止・留守）を休む：
#   boost  沸き増し（0x42）   → 終わるまで
#   stop   停止（0x43）       → 自動に戻されるまで
#   auto   自動（0x41）       → 次の昼の時間帯の始まりまで
#   ended  このサーバーの沸き増しが途中で終わった → 1時間（人が止めたのか、エコキュートが自分で終えたのか区別できないため短く）
#   shift / tank  夜を昼にずらす設定・タンクの運転モード → 次の昼の時間帯の始まりまで、毎日の設定だけを休む
# アプリ（画面のボタン・外出先からの操作）での操作は、あとから押したほうとして、これを終わりにする。
EXT_EPCS = (0xB0, 0xC7, 0xB6)
EXT_PENDING_S = 900   # 送った値が、この時間のうちに読めなければ、反映されなかったとみなす
OVERRIDE_TEXT = {"boost": "沸き増し（終わるまで）", "stop": "沸き上げの停止（自動に戻されるまで）", "auto": "沸き上げの自動",
                 "ended": "沸き増しの終了", "shift": "沸き上げの時間帯の設定", "tank": "タンクの運転モード"}


def eco_set(epc, edt):
    """エコキュートの設定を1つ送る（沸き上げの設定は、必ずここを通す）。成功なら None"""
    if epc in EXT_EPCS:
        with lock:
            t = state.setdefault("ext", None) or {}
            state["ext"] = t
            e = t.setdefault(f"{epc:02X}", {"seen": None})
            e.update(want=edt[0], at=time.time(), app=False)
    err = el.setc(conf["eco_ip"], conf["eco_eoj"], epc, edt)
    if err and epc in EXT_EPCS and "受け付けませんでした" in err:
        with lock:
            state["ext"][f"{epc:02X}"]["want"] = None
    return err


def ext_observe(epc, v, now=None):
    """読んだ値を前の値と比べる。外から変えられていれば (前の値, このサーバーが確かに送ってあった値か) を返す"""
    if v is None:
        return None
    now = now or time.time()
    with lock:
        t = state.get("ext") or {}
        state["ext"] = t
        e = t.setdefault(f"{epc:02X}", {"seen": None})
        old, want = e.get("seen"), e.get("want")
        if want is not None:
            if v == want:
                e.update(seen=v, want=None)   # 送った値が反映された
                return None
            if v == old and now - e.get("at", 0) < EXT_PENDING_S:
                return None                   # まだ反映を待っている
            e["want"] = None
            if old is None:
                e["seen"] = v
                return None
        e["seen"] = v
        return old if old is not None and v != old else None


def _next_day_start(now):
    d = now.replace(hour=int(conf["start_hour"]), minute=0, second=0, microsecond=0)
    return (d if now < d else d + timedelta(days=1)).timestamp()


def override_start(kind, until, now):
    """自動の沸き上げを休み始める（エコキュートには何も送らない）"""
    o = state.get("override")
    with lock:
        snap = (o or {}).get("before") or {k: state.get(k) for k in ("night_stop", "night_pending", "night_resume", "night_heat")}
        state["override"] = {"kind": kind, "at": now.timestamp(), "until": until, "before": snap}
        if kind not in ("shift", "tank"):
            state.update(by_us=False, ensure=False, night_stop=False, night_pending=False, night_resume=False, night_heat=None, min_heat=None)
            p = state.get("prep")
            if p and p.get("heating"):
                p.update(heating=False, stopped_at=time.time())
            guard.update(active=False, over=0, under=0)
            counters["over"] = counters["buy"] = 0
        elif kind == "tank":
            state["tank_by_us"] = False
    log(f"リモコンなどで設定が変えられたので、そちらを優先します：{OVERRIDE_TEXT[kind]}"
        + (f"（{datetime.fromtimestamp(until).strftime('%m/%d %H:%M')} まで、このアプリの自動の沸き上げを休みます）" if until else "（このアプリの自動の沸き上げを休みます）"))


def override_end(reason, restore=True, now=None):
    """優先をやめて、このサーバーの自動の沸き上げに戻す。restore：休む前の「夜は止める」などの状態に戻す"""
    o = state.get("override")
    if not o:
        return False
    now = now or datetime.now()
    with lock:
        state["override"] = None
        snap = o.get("before") or {}
        b0 = ((state.get("ext") or {}).get("B0") or {}).get("seen")
    log(f"自動の沸き上げに戻しました（{reason}）")
    if o["kind"] in ("shift", "tank"):
        return True
    nh = snap.get("night_heat")
    if restore and state.get("away") != "stop":
        if snap.get("night_stop"):
            if b0 == 0x43 or not eco_set(0xB0, b"\x43"):
                with lock:
                    state.update(night_stop=True, night_resume=bool(snap.get("night_resume")), night_pending=bool(snap.get("night_pending")))
                    if nh and not nh.get("started") and nh.get("until", 0) > now.timestamp():
                        state["night_heat"] = nh
        elif b0 in (0x42, 0x43):
            eco_set(0xB0, b"\x41")
    state["away_checked"] = 0
    # 毎日の設定の時間帯なら、今夜どう沸かすかを決め直す
    if now.hour >= conf["plan_hour"] or now.hour < 5:
        with lock:
            state["plan"] = dict(state.get("plan") or {}, date=None)
    return True


def override_detect(eco, now=None):
    """読んだ値から、外からの変更を見つける（eco_read のたびに呼ぶ）"""
    now = now or datetime.now()
    app = bool(((state.get("ext") or {}).get("B0") or {}).get("app"))
    b0, c7, b6 = eco.get("b0"), eco.get("shift_raw"), eco.get("tank_mode")
    old = ext_observe(0xB0, b0, now.timestamp())
    old7, old6 = ext_observe(0xC7, c7, now.timestamp()), ext_observe(0xB6, b6, now.timestamp())
    if not conf.get("respect_external", True):
        return
    o = state.get("override")
    if old is not None:
        kind = (o or {}).get("kind")
        if b0 == 0x42:
            override_start("boost", None, now)
        elif b0 == 0x43:
            override_start("stop", None, now)
        elif b0 == 0x41:
            if kind in ("boost", "stop"):
                override_end("リモコンなどの沸き増しが終わったため" if kind == "boost" else "リモコンなどで自動に戻されたため", restore=kind == "boost", now=now)
            elif old == 0x43:
                override_start("auto", _next_day_start(now), now)
            elif old == 0x42 and not app:
                # このサーバーの沸き増しが終わった。ほぼ満タンなら、エコキュートがふつうに終えたとみなす
                pct = remain_pct(eco)
                if pct is None or pct < 90:
                    override_start("ended", now.timestamp() + 3600, now)
        return
    if o or conf.get("night_method") == "stop" or not conf.get("shift"):
        return  # 「夜は止める」では、時間帯の設定・タンクの運転モードは使っていない
    # 昼のあいだに「ずらす」が終わるのは、エコキュートがその日の分を終えただけのことがあるので数えない
    if old7 is not None and not (old7 == 0x41 and conf["start_hour"] <= now.hour < conf["plan_hour"]):
        override_start("shift", _next_day_start(now), now)
    elif old6 is not None:
        override_start("tank", _next_day_start(now), now)


def override_tick(eco, now=None):
    """優先しているあいだの見張り。戻り値："all"＝自動の沸き上げをすべて休む／"plan"＝毎日の設定だけ休む／None"""
    o = state.get("override")
    if not o:
        return None
    now = now or datetime.now()
    if not conf.get("respect_external", True):
        override_end("リモコンなどの設定を優先しない設定にしたため", now=now)
        return None
    k = o["kind"]
    if o.get("until") and now.timestamp() >= o["until"]:
        override_end("優先する時間が終わったため", restore=k == "ended", now=now)
        return None
    if k == "boost" and eco:
        # 終わっても「沸き増し」のままの機種：沸かしていない状態が30分続いたら、終わったとみなす
        if eco.get("heating") is False:
            o.setdefault("idle", now.timestamp())
            if now.timestamp() - o["idle"] >= 1800:
                override_end("リモコンなどの沸き増しが終わったため", now=now)
                return None
        else:
            o.pop("idle", None)
    # 「自動に戻す」は沸かすなという意味ではないので、お湯が下限に近づいたら、こちらで沸かす（「停止」のあいだは沸かさない）
    if k == "auto" and min_hot_check(eco, now)[0] and not (eco or {}).get("heating"):
        override_end("お湯が決めた量より少なくなりそうなため", restore=False, now=now)
        return None
    if k == "ended" and hot_short(eco, now):
        override_end("お湯が足りなくなりそうなため", now=now)
        return None
    return "plan" if k in ("shift", "tank") else "all"


def override_public():
    o = state.get("override")
    return {"kind": o["kind"], "text": OVERRIDE_TEXT[o["kind"]], "at": o["at"], "until": o.get("until")} if o else None


def eco_read():
    ip, eoj = conf["eco_ip"], conf["eco_eoj"]
    if not ip:
        return None
    if eco_caps["set"] is None:
        m = el.get(ip, eoj, [0x9E])
        if m and 0x9E in m:
            eco_caps["set"] = prop_map(m[0x9E])
    v = el.get(ip, eoj, [0x80, 0xB0, 0xB2, 0xE1, 0xE2, 0xC0, 0xC7, 0xCA, 0xB6])
    if v is None:
        v = el.get(ip, eoj, [0xB0, 0xB2, 0xE1, 0xC7])
    eco = {"online": v is not None, "at": time.time()}
    if v:
        u8 = lambda e: v[e][0] if e in v and len(v[e]) >= 1 else None
        u16 = lambda e: int.from_bytes(v[e][:2], "big") if e in v and len(v[e]) >= 2 else None
        eco.update(heating=u8(0xB2) == 0x41 if u8(0xB2) is not None else None, manual=u8(0xB0) == 0x42 if u8(0xB0) is not None else None,
                   remain=u16(0xE1), tank=u16(0xE2), shift=u8(0xC7) == 0x41 if u8(0xC7) is not None else None,
                   shift_raw=u8(0xC7), shift_hour=u8(0xCA), tank_mode=u8(0xB6), b0=u8(0xB0))
    # 沸き上げの温度（沸き上げ湯温設定値 0xB3・℃）：読めない機種もあるので別に、30分に1回だけ読む
    ht = heat_temp_state
    if v and time.time() - ht.get("tried", 0) > 1800:
        ht["tried"] = time.time()
        try:
            r = el.get(ip, eoj, [0xB3], timeout=4)
            b3 = r.get(0xB3) if r else None
            if b3 and len(b3) >= 1 and 30 <= b3[0] <= 95:
                ht.update(value=int(b3[0]), at=time.time(), error=None)
            else:
                ht.update(error="エコキュートが沸き上げの温度を返しませんでした" if not b3 else f"読めた値が温度ではありません（{b3.hex().upper()}・おまかせの設定かもしれません）")
        except Exception as e:
            ht["error"] = f"読めませんでした：{e}"
    if ht.get("value") is not None:
        eco["heat_temp"] = ht["value"]
        eco["heat_temp_at"] = ht["at"]
    s = eco_caps["set"]
    eco["can_manual"] = s is None or 0xB0 in s
    eco["can_shift"] = s is None or 0xC7 in s
    eco["can_bath"] = s is None or 0xE3 in s
    # 湯はり（風呂の湯船にお湯をためる）の状態（風呂動作状態監視 0xEA）：読めない機種もあるので別に読む
    if v and eco.get("remain") is not None:
        try:
            bath_track(eco, datetime.now(), read_bath_status(ip, eoj))
        except Exception as e:
            print("湯はりの見張りでエラー:", e, flush=True)
    # 湯はりの様子（ボタンの表示に使う）：filling 湯はり中 / keeping 保温中 / stopped 停止 / なし＝読めない
    if bath_caps.get("raw") is not None and time.time() - bath_caps.get("raw_at", 0) < 600:
        eco["bath_state"] = BATH_STATES.get(bath_caps["raw"])
    with lock:
        state["eco"] = eco
    try:
        override_detect(eco)
    except Exception as e:
        print("リモコンなどでの変更の確認でエラー:", e, flush=True)
    return eco


# ================= 湯はり（風呂の湯船にためたお湯） =================
# 夕方の時刻より前に湯はりをしたら、そのお湯（タンクから減った量）は「夕方から使う予想」から差し引く。
# 早めに湯はりをしても、その分を沸かし足さないようにするため（使う予定のお湯を先に使っただけなので）。
# エコキュートが湯はりの状態（0xEA）を返さないときは、タンクの減り方（30分で一定以上・沸かしていないとき）で湯はりらしいものを見分ける。
bath_caps = {"ok": None, "fail": 0, "retry_at": 0}
BATH_GUESS_L = 70        # 湯はりとみなす、30分のタンクの減り（L）。エコキュートが湯はりの状態を返さないときだけ使う


def read_bath_status(ip, eoj):
    """湯はり中なら True、していなければ False、読めなければ None"""
    if bath_caps["ok"] is False and time.time() < bath_caps["retry_at"]:
        return None
    r = el.get(ip, eoj, [0xEA], timeout=3)
    b = r.get(0xEA) if r else None
    if not b:
        bath_caps["fail"] += 1
        if bath_caps["fail"] >= 3:
            bath_caps.update(ok=False, retry_at=time.time() + 6 * 3600)
        return None
    bath_caps.update(ok=True, fail=0, raw=b[0], raw_at=time.time())
    return b[0] == 0x41  # 0x41 湯はり中・0x42 停止・0x43 保温中


BATH_STATES = {0x41: "filling", 0x42: "stopped", 0x43: "keeping"}


def bath_control(action):
    """ボタンで湯はりを始める・止める（風呂自動モード設定 0xE3：0x41 入・0x42 切）。
    返り値：(結果の dict, エラーの文 or None)。機器への送信は、画面で確かめてから押されたときだけ"""
    ip, eoj = conf.get("eco_ip"), conf.get("eco_eoj") or "026B01"
    if not ip:
        return None, "エコキュートが登録されていません（お湯と太陽光の設定で登録してください）"
    if action not in ("start", "stop"):
        return None, "操作は start か stop です"
    s = eco_caps.get("set")
    if s is not None and 0xE3 not in s:
        return None, "この機種は、外から湯はりを始める・止める操作に対応していません（浴室・台所のリモコンの「お湯はり」をお使いください）"
    err = el.setc(ip, eoj, 0xE3, b"\x41" if action == "start" else b"\x42")
    word = "湯はりを始めました" if action == "start" else "湯はりを止めました"
    if err:
        log(f"ボタンの湯はり：できませんでした（{err}）")
        hint = "（リモコンで「お湯はり」の外からの操作が許可されていない・浴槽の栓や循環口の確認が必要な機種もあります）" if action == "start" else ""
        return None, f"エコキュートが受け付けませんでした：{err}{hint}"
    log(f"ボタンの湯はり：{word}")
    st = None
    try:
        r = el.get(ip, eoj, [0xEA], timeout=4)
        b = r.get(0xEA) if r else None
        if b:
            st = BATH_STATES.get(b[0])
            bath_caps.update(raw=b[0], raw_at=time.time())
    except Exception:
        pass
    with lock:
        state["bath_ctl"] = {"at": time.time(), "action": action}
    return {"ok": True, "action": action, "bath_state": st}, None


def bath_track(eco, now, filling):
    """湯はりを見張り、今日の夕方の時刻より前に湯はりで減ったタンクのお湯（L）を数える"""
    today = now.date().isoformat()
    b = state.get("bath") or {}
    if b.get("date") != today:
        b = {"date": today, "early_l": 0, "events": [], "samples": []}
    remain, heating = eco["remain"], bool(eco.get("heating"))
    ph = int(conf.get("prep_hour", 17))
    early = now.hour < ph
    if filling is not None:
        b["how"] = "エコキュートの湯はりの状態"
        if filling and not b.get("filling"):
            b["filling"] = {"at": now.strftime("%H:%M"), "remain": remain, "early": early}
        elif not filling and b.get("filling"):
            f = b.pop("filling")
            drop = max(0, f["remain"] - remain)
            if drop >= 20:
                b["events"].append({"at": f["at"], "liters": drop, "early": f["early"], "how": "湯はり"})
                if f["early"]:
                    b["early_l"] += drop
                    log(f"湯はり：{f['at']} に湯はりで {drop}L 使いました（夕方の時刻より前なので、夕方に残す量から差し引きます）")
    else:
        # 湯はりの状態が読めない：30分でタンクが大きく減ったら（沸かしていないとき）湯はりとみなす
        b["how"] = f"タンクの減り方（30分で{BATH_GUESS_L}L以上）"
        smp = [x for x in b.get("samples", []) if now.timestamp() - x[0] <= 1800]
        smp.append([now.timestamp(), remain, heating])
        b["samples"] = smp
        if not any(x[2] for x in smp) and smp[0][1] - remain >= BATH_GUESS_L and now.timestamp() - b.get("guess_at", 0) > 3600:
            drop = smp[0][1] - remain
            b["guess_at"] = now.timestamp()
            at = datetime.fromtimestamp(smp[0][0]).strftime("%H:%M")
            b["events"].append({"at": at, "liters": drop, "early": early, "how": "大きな使用（湯はりらしい）"})
            b["samples"] = [[now.timestamp(), remain, heating]]
            if early:
                b["early_l"] += drop
                log(f"湯はり：{at} ごろから30分でタンクが {drop}L 減りました（湯はりらしいので、夕方に残す量から差し引きます）")
    state["bath"] = b


def bath_early_liters(d):
    """d（今日）の夕方の時刻より前に湯はりで使ったタンクのお湯（L）"""
    if not conf.get("bath_early", True):
        return 0
    b = state.get("bath") or {}
    if b.get("date") != d.isoformat():
        return 0
    n = int(b.get("early_l") or 0)
    # 湯はりの途中も、ここまでに減った分を数える（湯はりの途中で沸かし始めないように）
    f = b.get("filling")
    cur = (state.get("eco") or {}).get("remain")
    if f and f.get("early") and cur is not None:
        n += max(0, f["remain"] - cur)
    return n


def meter_surplus_w():
    ip = conf["meter_ip"]
    if not ip:
        return None
    # スマートメーター（0288）は 0xE7、分電盤（0287）は 0xC6 が家全体の瞬時電力
    epc = 0xC6 if str(conf["meter_eoj"]).upper().startswith("0287") else 0xE7
    v = el.get(ip, conf["meter_eoj"], [epc], timeout=4)
    if not v or epc not in v or len(v[epc]) < 4:
        return None
    w = struct.unpack(">i", v[epc][:4])[0]
    if w in (0x7FFFFFFE, -0x7FFFFFFF, 0x7FFFFFFF):
        return None
    return -float(w)  # 買電がプラス・売電がマイナス → 余剰（売電）をプラスに


def aiseg_surplus_w():
    """AiSEG2 の「エネルギーの流れ」画面のデータ（/data/electricflow/111/update）から、
    いまの発電（g_capacity kW）と消費（u_capacity kW）を読み、余剰（発電－消費。プラス＝売電）を返す"""
    base = str(conf.get("aiseg_url") or "").strip().rstrip("/")
    if not base:
        return None
    if not base.startswith("http"):
        base = "http://" + base
    pm = urllib.request.HTTPPasswordMgrWithDefaultRealm()
    pm.add_password(None, base, conf.get("aiseg_user") or "aiseg", conf.get("aiseg_password") or "")
    opener = urllib.request.build_opener(urllib.request.HTTPDigestAuthHandler(pm), urllib.request.HTTPBasicAuthHandler(pm))
    body = urllib.parse.urlencode({"data": "{}"}).encode()
    try:
        with opener.open(urllib.request.Request(base + "/data/electricflow/111/update", data=body, method="POST"), timeout=8) as r:
            j = json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        state["aiseg_error"] = "AiSEG2 のパスワードが違います" if e.code == 401 else f"AiSEG2 でエラーになりました（HTTP {e.code}）"
        return None
    except Exception as e:
        state["aiseg_error"] = f"AiSEG2（{base}）に届きません：{e}"
        return None

    def num(v):
        if v is None:
            return None
        if isinstance(v, (int, float)):
            return float(v)
        t = str(v).translate(str.maketrans("０１２３４５６７８９．，", "0123456789.,")).replace(",", "").strip()
        try:
            return float("".join(ch for ch in t if ch in "0123456789."))
        except ValueError:
            return None
    if j.get("measReg") == 0:
        state["aiseg_error"] = "AiSEG2 に計測ユニットが登録されていません"
        return None
    g, u = num(j.get("g_capacity")), num(j.get("u_capacity"))
    if g is None or u is None:
        state["aiseg_error"] = "AiSEG2 の発電・消費の値を読めませんでした"
        return None
    state["aiseg_error"] = None
    state["power_at"] = time.time()
    state["power"] = {"generation_w": g * 1000, "consumption_w": u * 1000,
                      "buy_sell": {0: "buy", 1: "sell", 2: "none"}.get(j.get("lo_buy_sell"), "unknown"), "from": "AiSEG2"}
    return (g - u) * 1000


def aiseg_open(path, post=False):
    base = str(conf.get("aiseg_url") or "").strip().rstrip("/")
    if not base.startswith("http"):
        base = "http://" + base
    pm = urllib.request.HTTPPasswordMgrWithDefaultRealm()
    pm.add_password(None, base, conf.get("aiseg_user") or "aiseg", conf.get("aiseg_password") or "")
    opener = urllib.request.build_opener(urllib.request.HTTPDigestAuthHandler(pm), urllib.request.HTTPBasicAuthHandler(pm))
    req = urllib.request.Request(base + path, data=urllib.parse.urlencode({"data": "{}"}).encode() if post else None, method="POST" if post else "GET")
    with opener.open(req, timeout=10) as r:
        return r.read().decode("utf-8", "replace")


_CIRCUIT_RE = None


def aiseg_circuits():
    """AiSEG2 の回路ごとの、いまの電力（W）。/page/electricflow/1113?id=1,2,... を、同じページが返るまで読む"""
    import re
    global _CIRCUIT_RE
    if _CIRCUIT_RE is None:
        _CIRCUIT_RE = re.compile(r'<div class="c_value">(.*?)</div>\s*<div class="c_device">(.*?)</div>', re.S)
    zen = str.maketrans("０１２３４５６７８９．，", "0123456789.,")
    out, prev = {}, None
    for page in range(1, 21):
        html = aiseg_open(f"/page/electricflow/1113?id={page}")
        rows = []
        for val, dev in _CIRCUIT_RE.findall(html):
            name = re.sub(r"<[^>]+>", "", dev).replace("\u3000", " ").strip()
            name = re.sub(r"\s+", " ", name)
            if not name or name == "-":
                continue
            v = re.sub(r"[^0-9.]", "", val.translate(zen))
            rows.append((name, float(v) if v else 0.0))
        sig = ",".join(n for n, _ in rows)
        if not rows or sig == prev:
            break
        prev = sig
        for n, w in rows:
            out[n] = out.get(n, 0.0) + w
    return out


# ---- 時間ごと・回路ごとの電気の記録（AiSEG2 から1分ごとに読んで積み上げる） ----
energy = load_json(ENERGY_PATH, {"hours": {}})
energy_last = {"t": None}
ENERGY5_PATH = os.path.join(DIR, "energy5.json")
energy5 = load_json(ENERGY5_PATH, {})
eco_power = {"ok": None, "checked": 0}
eco_rest = {"base": None}


def eco_power_w():
    """エコキュートのいまの消費電力（W）。ECHONET Lite の瞬時消費電力（0x84）。対応していない機種は None"""
    if eco_power["ok"] is False and time.time() - eco_power["checked"] < 3600:
        return None
    try:
        v = el.get(conf["eco_ip"], conf["eco_eoj"], [0x84], timeout=3)
    except Exception:
        v = None
    eco_power["checked"] = time.time()
    if not v or 0x84 not in v or len(v[0x84]) < 2:
        eco_power["ok"] = False
        return None
    w = int.from_bytes(v[0x84][:2], "big")
    if w >= 0xFFFE:
        eco_power["ok"] = False
        return None
    eco_power["ok"] = True
    return float(w)


dev_power_fail = {}


def device_power_w(d):
    """ECHONET Lite の機器のいまの消費電力（0x84, W）。読めない機器は1時間ごとにだけ試す"""
    key = f'{d.get("ip")}/{d.get("eoj")}'
    if time.time() - dev_power_fail.get(key, 0) < 3600:
        return None
    try:
        v = el.get(d["ip"], d["eoj"], [0x84], timeout=2)
    except Exception:
        v = None
    if not v or 0x84 not in v or len(v[0x84]) < 2:
        dev_power_fail[key] = time.time()
        return None
    w = int.from_bytes(v[0x84][:2], "big")
    if w >= 0xFFFE:
        dev_power_fail[key] = time.time()
        return None
    dev_power_fail.pop(key, None)
    return float(w)


def aiseg_circuit_pages():
    """回路の一覧の確認用：AiSEG2 の回路のページごとの名前と、いまの電力"""
    import re
    out = []
    zen = str.maketrans("０１２３４５６７８９．，", "0123456789.,")
    prev = None
    for page in range(1, 21):
        html = aiseg_open(f"/page/electricflow/1113?id={page}")
        rows = []
        for val, dev in re.findall(r'<div class="c_value">(.*?)</div>\s*<div class="c_device">(.*?)</div>', html, re.S):
            name = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", dev).replace("\u3000", " ")).strip()
            rows.append({"name": name, "value": re.sub(r"<[^>]+>", "", val).translate(zen).strip()})
        sig = ",".join(r["name"] for r in rows)
        if not rows or sig == prev:
            break
        prev = sig
        out.append({"page": page, "rows": rows})
    return out


def energy5_report(day):
    with lock:
        return {"date": day, "slots": [dict(v, t=k[11:]) for k, v in sorted(energy5.items()) if k.startswith(day)]}


def energy_collect():
    now = time.time()
    use = gen = None
    circuits = {}
    src = None
    if conf.get("aiseg_url"):
        try:
            if aiseg_surplus_w() is not None:
                p = state.get("power") or {}
                use, gen, src = p.get("consumption_w"), p.get("generation_w"), "AiSEG2"
            circuits = aiseg_circuits()
            state["circuits_inst"] = dict(circuits)
        except Exception as e:
            state["aiseg_error"] = f"AiSEG2 の回路を読めませんでした：{e}"
    if use is None and conf.get("meter_ip"):
        w = meter_surplus_w()
        if w is not None:
            src = "スマートメーター"
            use, gen = (max(0.0, -w), 0.0)  # 買電だけ分かる（発電は分からない）
            state["power"] = {"generation_w": None, "consumption_w": None, "net_w": w, "from": src}
    # いまの電力が出る回路（100V）を覚えておく。出ない回路（200V）は「回路ごとの使用量（日）」の増えた分で記録する
    nz = [n for n, w in circuits.items() if w > 0]
    if nz:
        with lock:
            names = set(energy.get("inst_names") or [])
            if not names.issuperset(nz):
                energy["inst_names"] = sorted(names | set(nz))
    daily_ok = aiseg_daily["ok"]
    # エアコンなど、機器から直接読めるもの（AiSEG2 の回路ごとの使用量が読めないときだけ）
    for d in ([] if daily_ok else conf.get("power_devices") or []):
        w = device_power_w(d)
        if w is not None:
            nm = f'{d.get("name") or d.get("ip")}（直接）'
            circuits[nm] = circuits.get(nm, 0.0) + w
    # エコキュートの電気：AiSEG2 の回路に値が出ないときは、エコキュートから直接読む（ECHONET Lite の 0x84）。
    # それもできない機種は、沸き上げ中の「家全体 − 回路の合計」の増え方から推定する
    if src == "AiSEG2" and use is not None and not daily_ok:
        rest = max(0.0, use - sum(circuits.values()))
        if conf.get("eco_ip"):
            eco_w = sum(w for n, w in circuits.items() if "エコキュート" in n or "給湯" in n)
            heating = bool((state.get("eco") or {}).get("heating"))
            if eco_w <= 0:
                w = eco_power_w()
                if w is not None:
                    circuits["エコキュート（直接）"] = w
                    rest = max(0.0, rest - w)
                elif heating:
                    base = eco_rest["base"] if eco_rest["base"] is not None else 0.0
                    est = max(0.0, rest - base)
                    circuits["エコキュート（推定）"] = est
                    rest -= est
                if not heating:
                    # 沸き上げをしていないときの「回路に出ない分」をならしておく（推定の基準）
                    eco_rest["base"] = rest if eco_rest["base"] is None else eco_rest["base"] * 0.9 + rest * 0.1
        if rest > 0:
            circuits["その他（回路に出ない分）"] = rest
    last = energy_last["t"]
    energy_last["t"] = now
    if use is None or last is None:
        return
    dt = min(now - last, 180) / 3600.0  # 時間（h）。読めなかった間は長くても3分ぶんまで
    key = datetime.now().strftime("%Y-%m-%dT%H")
    with lock:
        h = energy["hours"].setdefault(key, {"use": 0.0, "gen": 0.0, "buy": 0.0, "sell": 0.0, "circuits": {}})
        net = (gen or 0.0) - use if src == "AiSEG2" else -use
        h["use"] += (use if src == "AiSEG2" else 0.0) * dt
        h["gen"] += (gen or 0.0) * dt
        h["buy"] += max(0.0, -net) * dt
        h["sell"] += max(0.0, net) * dt
        for n, w in circuits.items():
            h["circuits"][n] = h["circuits"].get(n, 0.0) + w * dt
        h["src"] = src
        demand_args = ((use if src == "AiSEG2" else 0.0), max(0.0, -net), dt)
        # 5分ごとの記録（8日分）
        n5 = datetime.now()
        k5 = n5.strftime("%Y-%m-%dT%H:") + f"{n5.minute // 5 * 5:02d}"
        f = energy5.setdefault(k5, {"use": 0.0, "gen": 0.0, "buy": 0.0, "sell": 0.0, "circuits": {}})
        f["use"] += (use if src == "AiSEG2" else 0.0) * dt
        f["gen"] += (gen or 0.0) * dt
        f["buy"] += max(0.0, -net) * dt
        f["sell"] += max(0.0, net) * dt
        for n, w in circuits.items():
            f["circuits"][n] = f["circuits"].get(n, 0.0) + w * dt
        cut5 = (n5 - timedelta(days=8)).strftime("%Y-%m-%dT%H:%M")
        for k in [k for k in energy5 if k < cut5]:
            del energy5[k]
        cut = (datetime.now() - timedelta(days=40)).strftime("%Y-%m-%dT%H")
        for k in [k for k in energy["hours"] if k < cut]:
            del energy["hours"][k]
    try:
        demand_tick(*demand_args)
    except Exception as e:
        print("電力の見張りでエラー:", e, flush=True)


# ---- AiSEG2 の「回路ごとの使用電力量（日）」と「湯」の画面（200V の回路も入っている） ----
aiseg_daily = {"date": None, "last": {}, "ok": False, "at": 0, "pages": None, "hist": [], "patterns": []}


def _graph_params(d):
    t = f"{d.year}/{d.month}/{d.day}"
    c = f"{d.year},{d.month},{d.day}"
    return urllib.parse.urlencode({"term": t, "termStr": "day", "day": c, "week": c, "month": c, "year": c})


def aiseg_daily_circuits(d=None):
    """その日の回路ごとの使用電力量（kWh）。582（1ページ目）と 583?id=2… を読む。読めなければ 581（上位5つ＋その他）"""
    import re
    d = d or date.today()
    rx = re.compile(r'<div class="a_label">(.*?)</div>\s*<div class="a_value">([0-9.,０-９．]*)\s*kWh</div>', re.S)
    zen = str.maketrans("０１２３４５６７８９．，", "0123456789.,")

    def rows(html):
        out = {}
        for name, val in rx.findall(html):
            n = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", name).replace("\u3000", " ")).strip()
            v = val.translate(zen).replace(",", "")
            if n and n != "-" and v:
                out[n] = out.get(n, 0.0) + float(v)
        return out
    full = {}
    used = []
    pats = aiseg_page_patterns(d)
    # 前に回路が見つかった読み方だけを使う（AiSEG2 に負担をかけないため）。1時間ごとに全部の読み方を試し直す
    known = aiseg_daily.get("patterns") or []
    if known and time.time() - aiseg_daily.get("probed", 0) < 3600:
        pats = [x for x in pats if x[0] in known] or pats
    else:
        aiseg_daily["probed"] = time.time()
    for name, make in pats:
        got, prev_sig = 0, None
        for i in range(1, 13):
            path = make(i)
            if path is None:
                continue
            try:
                r = rows(aiseg_open(path))
            except Exception:
                break
            sig = ",".join(r)
            if not r or sig == prev_sig:
                break
            prev_sig = sig
            new = {k: v for k, v in r.items() if k not in full}
            full.update(r)
            got += len(new)
        if got:
            used.append(name)
    if full:
        aiseg_daily["patterns"] = used
        return full, "all"
    r = rows(aiseg_open(f"/page/graph/581?{_graph_params(d)}"))
    r.pop("その他", None)
    return r, "top5"


def aiseg_page_patterns(d):
    """「回路ごとの使用電力量（日）」の、ページの読み方の候補（機種・版によって違うため、全部試して回路を集める）"""
    import base64
    q = _graph_params(d)

    def b64(i):
        j = {"day": [d.year, d.month, d.day], "term": f"{d.year}/{d.month}/{d.day}", "termStr": "day", "id": str(i)}
        return urllib.parse.quote(base64.b64encode(json.dumps(j, separators=(",", ":")).encode()).decode())
    return [
        ("582+583?id", lambda i: f"/page/graph/582?{q}" if i == 1 else f"/page/graph/583?id={i}&{q}"),
        ("582?id", lambda i: f"/page/graph/582?id={i}&{q}"),
        ("582&page", lambda i: f"/page/graph/582?{q}&page={i}"),
        ("582?data", lambda i: f"/page/graph/582?data={b64(i)}"),
        ("583?data", lambda i: None if i == 1 else f"/page/graph/583?data={b64(i)}"),
    ]


def aiseg_hot_hourly():
    """AiSEG2 の「湯」の画面：1時間ごとのお湯の使用量（L）。今日と昨日"""
    import re
    h = aiseg_open("/page/graph/55111")
    m = re.search(r"var graph_data\s*=\s*(\{.*?\});", h, re.S)
    if not m:
        return None
    j = json.loads(m.group(1))
    return {"today": j.get("total1") or [], "yesterday": j.get("total2") or []}


# ---- AiSEG2 の回路の電力を Home Assistant に送る（センサーとして） ----
aiseg_ha_state = {"sent": {}, "error": None, "at": 0}


def aiseg_sensor_id(name):
    """回路の名前（日本語）から、変わらないセンサーの ID を作る"""
    import hashlib
    return "sensor.hp_aiseg_" + hashlib.md5(name.encode("utf-8")).hexdigest()[:8]


def aiseg_to_ha(now=None, post=None):
    """いまの電力が読める回路（100V）を、値が変わったとき（3W 以上）か5分ごとに Home Assistant へ送る。
    Home Assistant を再起動すると消えるが、次に送ったときにまた出てくる"""
    if not conf.get("aiseg_to_ha", True) or not conf.get("aiseg_url") or not conf.get("ha_token"):
        return 0
    post = post or (lambda eid, body: ha_req("POST", f"/api/states/{eid}", body))
    now = now or time.time()
    inst = state.get("circuits_inst") or {}
    names = set(energy.get("inst_names") or [])
    n = 0
    for name, w in inst.items():
        if name not in names and w <= 0:
            continue  # いまの値が出ない回路（200V など）は送らない
        eid = aiseg_sensor_id(name)
        last = aiseg_ha_state["sent"].get(eid)
        w = round(float(w))
        if last and abs(last[1] - w) < 3 and now - last[0] < 300:
            continue
        try:
            post(eid, {"state": str(w), "attributes": {"friendly_name": f"AiSEG2 {name}", "unit_of_measurement": "W",
                                                       "device_class": "power", "state_class": "measurement",
                                                       "homepanel_aiseg": True, "circuit": name, "icon": "mdi:flash"}})
            aiseg_ha_state["sent"][eid] = (now, w)
            aiseg_ha_state["error"] = None
            n += 1
        except Exception as e:
            aiseg_ha_state["error"] = f"Home Assistant に送れませんでした：{e}"
            break
    aiseg_ha_state["at"] = now
    return n


def circuits_now():
    """回路ごとのいまの電力（W）：[{name, w, est}]。
    100V の回路は AiSEG2 の「いまの電力」の値。200V の回路（いまの値が出ない）は、1日の使用量が直近5〜20分で増えた分から平均の電力を出す（est=True）"""
    inst = state.get("circuits_inst") or {}
    inst_names = set(energy.get("inst_names") or [])
    out = [{"name": n, "w": round(w), "est": False} for n, w in inst.items() if n in inst_names or w > 0]
    hist = aiseg_daily.get("hist") or []
    if len(hist) >= 2:
        t1, c1, _ = hist[-1]
        # 5分以上前の記録のうち、いちばん新しいもの（使用量の値は細かく変わらないので、少し長めの間隔で割る）
        old = [h for h in hist if t1 - h[0] >= 290]
        if old:
            t0, c0, _ = old[-1]
            hours = (t1 - t0) / 3600
            for n, kwh in c1.items():
                if n in inst_names or n in inst:
                    continue
                if n in c0:
                    w = max(0.0, (kwh - c0[n]) * 1000 / hours)
                    out.append({"name": n, "w": round(w), "est": True, "minutes": round((t1 - t0) / 60)})
    out.sort(key=lambda x: -x["w"])
    return out


def hourly_fill_tick(today, cur, now=None):
    """回路ごとの時間別の記録を、AiSEG2 の「1日の使用量」に合わせて足りない分を足す。
    いまの電力（W）の積み上げで記録できている回路（100V など）は足さない。200V の機器のように、いまの電力が
    出ない・ときどきしか出ない回路は、その日の記録の合計が1日の使用量より少ない分を、いまの時間（5分）に入れる。
    起動したときに足りない分（止まっていた間の分）は、1つの時間にまとめて入れないように起点にする。lock の中で呼ぶ"""
    now = now or datetime.now()
    dk = today.isoformat()
    rec = {}
    for k, h in energy["hours"].items():
        if k.startswith(dk):
            for n, v in (h.get("circuits") or {}).items():
                rec[n] = rec.get(n, 0.0) + v
    first = aiseg_daily["date"] != dk
    if first:
        # 起動したとき：いまの不足分は数えない。日が変わったとき：0 から
        off = {} if aiseg_daily["date"] else {n: max(0.0, kwh * 1000 - rec.get(n, 0.0)) for n, kwh in cur.items()}
        aiseg_daily.update(date=dk, offset=off)
    off = aiseg_daily.get("offset") or {}
    hk = now.strftime("%Y-%m-%dT%H")
    k5 = now.strftime("%Y-%m-%dT%H:") + f"{now.minute // 5 * 5:02d}"
    added = {}
    for n, kwh in cur.items():
        extra = kwh * 1000 - off.get(n, 0.0) - rec.get(n, 0.0)
        if extra > 0.5:
            added[n] = extra
    if added:
        h = energy["hours"].setdefault(hk, {"use": 0.0, "gen": 0.0, "buy": 0.0, "sell": 0.0, "circuits": {}})
        f = energy5.setdefault(k5, {"use": 0.0, "gen": 0.0, "buy": 0.0, "sell": 0.0, "circuits": {}})
        for n, wh in added.items():
            h["circuits"][n] = h["circuits"].get(n, 0.0) + wh
            f["circuits"][n] = f["circuits"].get(n, 0.0) + wh
    aiseg_daily["last"] = dict(cur)
    return added


def aiseg_daily_tick():
    """5分ごと：回路ごとの1日の使用量の増えた分を、いまの時間・5分の記録に入れる（いまの電力が出ない 200V の回路のため）"""
    if not conf.get("aiseg_url"):
        return
    today = date.today()
    try:
        cur, kind = aiseg_daily_circuits(today)
    except Exception as e:
        aiseg_daily["ok"] = False
        print("AiSEG2 の回路ごとの使用量を読めませんでした:", e, flush=True)
        return
    aiseg_daily.update(ok=bool(cur), at=time.time(), pages=kind)
    # 直近20分の「1日の使用量」の記録（200V の回路のいまの電力を、増え方から出す）
    hist = aiseg_daily.setdefault("hist", [])
    if hist and hist[-1][2] != today.isoformat():
        hist.clear()
    hist.append((time.time(), dict(cur), today.isoformat()))
    while hist and time.time() - hist[0][0] > 1200:
        hist.pop(0)
    with lock:
        day = energy.setdefault("days", {}).setdefault(today.isoformat(), {})
        day["circuits_kwh"] = {k: round(v, 3) for k, v in cur.items()}
        hourly_fill_tick(today, cur)
    # 過去7日の回路ごとの使用量も、まだ無ければ1日ずつ読んでおく（電気の分析の「回路別」用）
    for i in range(1, 8):
        dk = (today - timedelta(days=i)).isoformat()
        with lock:
            have = "circuits_kwh" in energy.setdefault("days", {}).setdefault(dk, {})
        if not have:
            try:
                past, _ = aiseg_daily_circuits(today - timedelta(days=i))
                with lock:
                    energy["days"][dk]["circuits_kwh"] = {k: round(v, 3) for k, v in past.items()}
            except Exception:
                pass
            break
    # 今月の日ごとの発電量（AiSEG2 の「発電量（月）」の画面）。日射量→発電量の学習に使う（1日1回）
    if aiseg_daily.get("gen_month_day") != today.isoformat():
        try:
            import re
            htm = aiseg_open("/page/graph/51311")
            m = re.search(r"var graph_data\s*=\s*(\{.*?\});", htm, re.S)
            if m:
                vals = json.loads(m.group(1)).get("total1") or []
                with lock:
                    for i, v in enumerate(vals):
                        dd = today.replace(day=1) + timedelta(days=i)
                        if dd.month != today.month or dd >= today or not v:
                            continue
                        rec = energy.setdefault("days", {}).setdefault(dd.isoformat(), {})
                        rec["gen_kwh"] = round(float(v), 2)
                        rec["gen_from_aiseg"] = True
            aiseg_daily["gen_month_day"] = today.isoformat()
        except Exception as e:
            print("AiSEG2 の月の発電量を読めませんでした:", e, flush=True)
    try:
        hot = aiseg_hot_hourly()
        if hot:
            with lock:
                state["hot_hourly"] = hot
                day = energy["days"].setdefault(today.isoformat(), {})
                day["hot_use_l"] = sum(x or 0 for x in hot["today"])
                day["hot_h"] = [round(float(x or 0), 1) for x in hot["today"]][:24]
                y = (today - timedelta(days=1)).isoformat()
                yd = energy["days"].setdefault(y, {})
                yd["hot_use_l"] = sum(x or 0 for x in hot["yesterday"])
                if len(hot["yesterday"] or []) >= 24:
                    yd["hot_h"] = [round(float(x or 0), 1) for x in hot["yesterday"]][:24]
                state["hot_from_aiseg"] = True
    except Exception as e:
        print("AiSEG2 の湯の量を読めませんでした:", e, flush=True)


# ---- 30分ごとの電力（デマンド）。30分の使用量 ÷ 0.5時間 ＝ 平均の電力（kW） ----
ENERGY30_PATH = os.path.join(DIR, "energy30.json")
energy30 = load_json(ENERGY30_PATH, {})  # "YYYY-MM-DDTHH:MM"（:00 か :30）→ {"use": Wh, "buy": Wh}
demand_state = {"notified": None, "last": None}


def slot30(dt):
    return dt.strftime("%Y-%m-%dT%H:") + ("00" if dt.minute < 30 else "30")


def demand_limit():
    """見張る上限（kW）と、その理由。設定が無ければ、直近12か月の30分ごとの最大"""
    v = float(conf.get("demand_limit_kw") or 0)
    if v > 0:
        return v, "設定した値"
    key = "buy" if conf.get("demand_target") == "buy" else "use"
    cut = (datetime.now() - timedelta(days=365)).strftime("%Y-%m-%dT%H:%M")
    cur = slot30(datetime.now())
    with lock:
        items = [(k, float(x.get(key) or 0) * 2 / 1000) for k, x in energy30.items() if cut <= k < cur]
    if not items:
        return None, "記録がまだありません"
    k, v = max(items, key=lambda t: t[1])
    days = len({kk[:10] for kk, _ in items})
    return v, f"直近12か月の最大・{int(k[5:7])}/{int(k[8:10])} {k[11:]}（記録 {days} 日分から）"


def demand_tick(use_w, buy_w, dt_h):
    """1分ごと：いまの30分の使用量を積み上げ、このまま使い続けたときの30分の電力を予想して、上限に近づいたら知らせる"""
    now = datetime.now()
    k = slot30(now)
    with lock:
        x = energy30.setdefault(k, {"use": 0.0, "buy": 0.0})
        x["use"] += (use_w or 0) * dt_h
        x["buy"] += (buy_w or 0) * dt_h
        cut = (now - timedelta(days=400)).strftime("%Y-%m-%dT%H:%M")
        if len(energy30) > 400 * 48 + 100:
            for kk in [kk for kk in energy30 if kk < cut]:
                del energy30[kk]
    key = "buy" if conf.get("demand_target") == "buy" else "use"
    w_now = (buy_w if key == "buy" else use_w) or 0
    start = now.replace(minute=0 if now.minute < 30 else 30, second=0, microsecond=0)
    left_h = max(0.0, (start + timedelta(minutes=30) - now).total_seconds() / 3600)
    projected = (x[key] + w_now * left_h) * 2 / 1000  # kW
    limit, how = demand_limit()
    margin = float(conf.get("demand_margin_kw") or 0.5)
    demand_state["last"] = {"slot": k, "so_far_kw": round(x[key] * 2 / 1000, 2), "projected_kw": round(projected, 2), "now_kw": round(w_now / 1000, 2),
                            "limit_kw": round(limit, 2) if limit else None, "limit_how": how, "warn_kw": round(limit - margin, 2) if limit else None, "target": key}
    if not conf.get("demand_enabled") or not limit:
        return
    # 30分の初めのうちは予想がぶれやすいので、5分たってから判断する
    if (now - start).total_seconds() < 300 or demand_state["notified"] == k:
        return
    if projected > limit - margin:
        demand_state["notified"] = k
        what = "買っている電気" if key == "buy" else "使っている電気"
        rest = (f"上限 {limit:.1f}kW を超えそうです" if projected >= limit else f"上限 {limit:.1f}kW まであと {limit - projected:.1f}kW です")
        msg = (f"この30分（{start.strftime('%H:%M')}〜）の{what}が {projected:.1f}kW になりそうです。{rest}（{how}）。"
               f"いま {w_now / 1000:.1f}kW 使っています。")
        log("電力の見張り：" + msg)
        state["demand_alert"] = {"at": time.time(), "message": msg, "slot": k}
        for target in conf.get("demand_notify") or []:
            try:
                dom, svc = str(target).split(".", 1)
                if dom != "notify":
                    continue
                ha_call("notify", svc, {"title": "⚡ 電気の使いすぎに注意", "message": msg})
            except Exception as e:
                log(f"電力の見張り：{target} に知らせられませんでした（{e}）")


# ================= 自給率を上げる（オプション） =================
ss = {"sell_since": None, "buy_since": None, "notified_at": 0, "aircon": {}, "loads": {}, "last": None}


def _in_hours(now, a, b):
    a, b = int(a), int(b)
    return a <= now.hour < b if a < b else (now.hour >= a or now.hour < b)


def self_rate_today():
    """今日の自給率（%）：1 − 買った電気 ÷ 使った電気"""
    pre = date.today().isoformat()
    use = buy = 0.0
    with lock:
        for k, v in energy["hours"].items():
            if k.startswith(pre):
                use += float(v.get("use") or 0)
                buy += float(v.get("buy") or 0)
    if use <= 0:
        return None
    return round(max(0.0, min(100.0, (1 - buy / use) * 100)), 1)


def ss_notify_send(title, msg):
    for target in conf.get("demand_notify") or []:
        try:
            dom, svc = str(target).split(".", 1)
            if dom == "notify":
                ha_call("notify", svc, {"title": title, "message": msg})
        except Exception as e:
            log(f"{title}：{target} に知らせられませんでした（{e}）")


def selfsuff_tick(surplus, now=None):
    """売電（surplus＞0）・買電（surplus＜0）が続いた時間を見て、通知・エアコン・余剰で動かす機器を動かす"""
    now = now or datetime.now()
    t = now.timestamp()
    if surplus is None:
        return
    ss["sell_since"] = (ss["sell_since"] or t) if surplus > 0 else None
    ss["buy_since"] = (ss["buy_since"] or t) if surplus < 0 else None
    sell_kw, buy_kw = max(0.0, surplus) / 1000, max(0.0, -surplus) / 1000
    ss["last"] = {"at": t, "sell_kw": round(sell_kw, 2), "buy_kw": round(buy_kw, 2)}

    def held(key, minutes):
        return ss[key] is not None and t - ss[key] >= minutes * 60

    # 1. いま使うとお得の知らせ
    if conf.get("ss_notify") and _in_hours(now, conf.get("ss_notify_from", 9), conf.get("ss_notify_to", 15)):
        kw = float(conf.get("ss_notify_kw") or 1.5)
        mn = float(conf.get("ss_notify_min") or 10)
        if sell_kw >= kw and held("sell_since", mn) and t - ss["notified_at"] > 7200:
            ss["notified_at"] = t
            msg = (f"太陽光の電気が {sell_kw:.1f}kW 余って売電しています（{int(mn)}分以上）。"
                   "いま洗濯機・食器洗い機・乾燥機などを使うと、買う電気を増やさずに済みます。")
            log("自給率：" + msg)
            state["ss_alert"] = {"at": t, "message": msg}
            ss_notify_send("☀ いま使うとお得です", msg)

    # 2. 余剰でエアコンを先に動かす（動いているエアコンだけ）
    ac_on = conf.get("ss_aircon") and conf.get("ha_token") and _in_hours(now, conf.get("ss_aircon_from", 10), conf.get("ss_aircon_to", 16))
    for eid in list(set(conf.get("ss_aircon_entities") or []) | set(ss["aircon"])):
        st = ss["aircon"].get(eid)
        want = ac_on and eid in (conf.get("ss_aircon_entities") or [])
        try:
            if st is None and want and sell_kw >= float(conf.get("ss_aircon_kw") or 1.0) and held("sell_since", 10):
                a = ha_state(eid) or {}
                mode = a.get("state")
                cur = (a.get("attributes") or {}).get("temperature")
                if mode in ("cool", "heat") and cur is not None:
                    off = max(0.5, min(3.0, float(conf.get("ss_aircon_offset") or 1.0)))
                    new = round((float(cur) - off if mode == "cool" else float(cur) + off) * 2) / 2
                    ha_call("climate", "set_temperature", {"entity_id": eid, "temperature": new})
                    ss["aircon"][eid] = {"base": float(cur), "set": new, "mode": mode, "at": t}
                    log(f"自給率：電気が余っているので、{eid} を {cur}℃ → {new}℃ にしました（{'冷房' if mode == 'cool' else '暖房'}を先に）")
            elif st is not None and (not want or held("buy_since", 10)):
                a = ha_state(eid) or {}
                cur = (a.get("attributes") or {}).get("temperature")
                # 人が温度を変えていたら、そのままにする
                if a.get("state") == st["mode"] and cur is not None and abs(float(cur) - st["set"]) < 0.01:
                    ha_call("climate", "set_temperature", {"entity_id": eid, "temperature": st["base"]})
                    log(f"自給率：{eid} を元の {st['base']}℃ に戻しました")
                ss["aircon"].pop(eid, None)
        except Exception as e:
            print("自給率（エアコン）でエラー:", e, flush=True)

    # 3. 余剰で動かす機器（電気自動車・蓄電池の充電など）
    ld_on = conf.get("ss_loads") and conf.get("ha_token") and _in_hours(now, conf.get("ss_loads_from", 9), conf.get("ss_loads_to", 16))
    mn = float(conf.get("ss_loads_min") or 10)
    items = {x["entity"]: x for x in conf.get("ss_loads_items") or [] if isinstance(x, dict) and x.get("entity")}
    for eid in list(set(items) | set(ss["loads"])):
        it = items.get(eid) or {}
        dom = eid.split(".")[0]
        try:
            if eid not in ss["loads"] and ld_on and it and sell_kw >= float(it.get("on_kw") or 1.5) and held("sell_since", mn):
                a = ha_state(eid) or {}
                if a.get("state") == "off":
                    ha_call(dom, "turn_on", {"entity_id": eid})
                    ss["loads"][eid] = {"at": t}
                    log(f"自給率：電気が {sell_kw:.1f}kW 余っているので、{it.get('name') or eid} を入れました")
            elif eid in ss["loads"] and (not ld_on or not it or (buy_kw >= float(it.get("off_kw") or 0.3) and held("buy_since", 5))):
                ha_call(dom, "turn_off", {"entity_id": eid})
                ss["loads"].pop(eid, None)
                why = "買う電気が増えた" if ld_on and it else "時間外・設定がオフ"
                log(f"自給率：{why}ので、{it.get('name') or eid} を切りました")
        except Exception as e:
            print("自給率（余剰で動かす機器）でエラー:", e, flush=True)


def selfsuff_public():
    return {"rate": self_rate_today(), "show": bool(conf.get("ss_show")), "target": int(conf.get("ss_target_pct") or 0),
            "now": ss.get("last"), "alert": state.get("ss_alert"),
            "aircon": sorted(ss["aircon"]), "loads": sorted(ss["loads"]), "partial": state.get("solar_partial")}


def auto_now():
    """いま自動で動いていること（理由つき）。ホーム画面に1行ずつ出す"""
    out = []
    ov = override_public()
    if ov:
        out.append({"icon": "🎛", "text": f"リモコンなどでの設定を優先しています：{ov['text']}"})
    mh = state.get("min_heat") or {}
    if mh.get("on"):
        out.append({"icon": "♨", "text": f"お湯を {conf.get('hot_min_l')}L より減らさないように沸かしています（{mh['target']}L まで）"})
    a = state.get("away")
    if a:
        out.append({"icon": "🧳", "text": "留守のため、お湯の沸き上げを止めています" if a == "stop" else "留守からの帰りに合わせて、お湯を沸かしています"})
    g = guard_public()
    if g.get("active"):
        out.append({"icon": "⏸", "text": "買う電気が多いので、お湯の沸き上げを一時停止しています" + (f"（{g['reason']}）" if g.get("reason") else "")})
    elif g.get("short"):
        out.append({"icon": "♨", "text": f"買う電気が多いですが、お湯が足りなくなりそうなので沸かしています（{g['short']}）"})
    if state.get("by_us"):
        out.append({"icon": "☀", "text": "太陽光の余った電気で、お湯を沸かしています"})
    nh = state.get("night_heat")
    if nh and nh.get("start") and nh["start"] > time.time():
        out.append({"icon": "🌙", "text": f"今夜は {datetime.fromtimestamp(nh['start']).strftime('%H:%M')} からお湯を沸かします（朝に近いほど冷める分が少なく安いため）"})
    elif state.get("night_stop"):
        out.append({"icon": "🌙", "text": "晴れの予報なので、夜の沸き上げを止めて昼に沸かします"})
    sp = state.get("solar_partial")
    if sp and sp.get("frac") and sp.get("date") in (date.today().isoformat(), (date.today() + timedelta(days=1)).isoformat()):
        out.append({"icon": "⛅", "text": f"くもりでも昼に約{round(sp['frac'] * 100)}%ぶん沸かせる見込みなので、夜の沸き上げを減らしています"})
    if ss["aircon"]:
        out.append({"icon": "❄", "text": f"電気が余っているので、エアコン {len(ss['aircon'])}台を先に動かしています（買う電気が増えたら元の温度に戻します）"})
    if ss["loads"]:
        names = [next((x.get("name") for x in conf.get("ss_loads_items") or [] if x.get("entity") == e), None) or e for e in ss["loads"]]
        out.append({"icon": "🔌", "text": "電気が余っているので動かしています：" + "、".join(names)})
    al = state.get("demand_alert")
    if al and time.time() - al.get("at", 0) < 1800:
        out.append({"icon": "⚡", "text": "この30分の電気が上限に近づいています"})
    return out


def demand_report(day):
    key_day = day
    lim, how = demand_limit()
    with lock:
        slots = [dict(v, t=k[11:]) for k, v in sorted(energy30.items()) if k.startswith(key_day)]
        # 月ごとの最大（直近12か月）
        months = {}
        for k, v in energy30.items():
            for f in ("use", "buy"):
                kw = float(v.get(f) or 0) * 2 / 1000
                m = months.setdefault(k[:7], {"use": 0.0, "buy": 0.0})
                m[f] = max(m[f], round(kw, 2))
    return {"date": day, "slots": slots, "limit_kw": lim, "limit_how": how, "margin_kw": float(conf.get("demand_margin_kw") or 0.5),
            "target": conf.get("demand_target"), "months": dict(sorted(months.items())[-13:]), "now": demand_state.get("last")}


def ha_notify_services():
    try:
        svcs = ha_req("GET", "/api/services") or []
        for d in svcs:
            if d.get("domain") == "notify":
                return sorted("notify." + k for k in (d.get("services") or {}))
    except Exception:
        pass
    return []


def energy_loop():
    saved = time.time()
    while True:
        try:
            energy_collect()
            try:
                aiseg_to_ha()
            except Exception as e:
                print("AiSEG2 の回路を Home Assistant に送るところでエラー:", e, flush=True)
        except Exception as e:
            print("電気の記録でエラー:", e, flush=True)
        if time.time() - aiseg_daily["at"] > 55:
            try:
                aiseg_daily_tick()
            except Exception as e:
                aiseg_daily["at"] = time.time()
                print("回路ごとの使用量でエラー:", e, flush=True)
        if time.time() - saved > 300:
            with lock:
                save_json(ENERGY_PATH, energy)
                save_json(ENERGY5_PATH, energy5)
                save_json(ENERGY30_PATH, energy30)
            saved = time.time()
        time.sleep(60)


# ================= 電気料金（電力会社のプランの単価で計算） =================
TARIFF_PATHS = ["/usr/local/share/homepanel/tariffs.json", os.path.join(os.path.dirname(os.path.abspath(__file__)), "tariffs.json")]
_tariffs = {"path": None, "mtime": None, "data": {}}


def tariffs():
    """プランの単価表。サーバーの更新（homepanel-update）が毎日 GitHub から新しくする"""
    for p in TARIFF_PATHS:
        try:
            m = os.path.getmtime(p)
        except OSError:
            continue
        if _tariffs["path"] != p or _tariffs["mtime"] != m:
            _tariffs.update(path=p, mtime=m, data=load_json(p, {}) or {})
        return _tariffs["data"]
    return {}


def find_plan(pid):
    if pid == "custom":
        c = conf.get("tariff_custom") or {}
        day, night = float(c.get("day_rate") or 0), c.get("night_rate")
        bands = []
        if night not in (None, "", 0):
            ns, ne = int(c.get("night_start", 23)), int(c.get("night_end", 7))
            hours = [h % 24 for h in range(ns, ns + ((ne - ns) % 24 or 24))]
            bands.append({"name": f"夜間（{ns}〜{ne}時）", "rate": float(night), "when": [{"days": "all", "hours": hours}]})
        bands.append({"name": "昼間" if bands else "電力量料金", "rate": day})
        return {"id": "custom", "name": "自分で入力"}, {"id": "custom", "name": "自分で入力した単価", "contract": "none",
                                                     "versions": [{"from": "2000-01-01", "basic": {"type": "fixed", "yen": float(c.get("basic") or 0)},
                                                                   "energy": {"type": "tou", "bands": bands}}]}
    for pr in tariffs().get("providers", []):
        for pl in pr.get("plans", []):
            if pl.get("id") == pid:
                return pr, pl
    return None, None


def plan_version(pl, d):
    vs = sorted(pl.get("versions") or [], key=lambda v: v.get("from", ""))
    cur = vs[0] if vs else {}
    for v in vs:
        if v.get("from", "") <= d.isoformat():
            cur = v
    return cur


# ================= 日本の祝日（法律どおりに計算する。振替休日・国民の休日を含む） =================
_jp_hol_cache = {}


def jp_holidays(y):
    """y 年の祝日（date の集合）。春分・秋分は 1980〜2099 年の近似式"""
    if y in _jp_hol_cache:
        return _jp_hol_cache[y]

    def nth_monday(m, n):
        d = date(y, m, 1)
        d += timedelta(days=(7 - d.weekday()) % 7)
        return d + timedelta(weeks=n - 1)
    spring = int(20.8431 + 0.242194 * (y - 1980) - int((y - 1980) / 4))
    autumn = int(23.2488 + 0.242194 * (y - 1980) - int((y - 1980) / 4))
    h = {date(y, 1, 1), nth_monday(1, 2), date(y, 2, 11), date(y, 2, 23), date(y, 3, spring), date(y, 4, 29),
         date(y, 5, 3), date(y, 5, 4), date(y, 5, 5), nth_monday(7, 3), date(y, 8, 11), nth_monday(9, 3),
         date(y, 9, autumn), nth_monday(10, 2), date(y, 11, 3), date(y, 11, 23)}
    # 国民の休日：祝日にはさまれた平日
    for d in sorted(h):
        mid = d + timedelta(days=1)
        if mid not in h and (mid + timedelta(days=1)) in h and mid.weekday() != 6:
            h.add(mid)
    # 振替休日：日曜の祝日の、次の祝日でない日
    for d in sorted(h):
        if d.weekday() == 6:
            n = d + timedelta(days=1)
            while n in h:
                n += timedelta(days=1)
            h.add(n)
    _jp_hol_cache[y] = h
    return h


def is_jp_holiday(d):
    """祝日か（料金表の祝日の一覧にあるか、計算で祝日になる日）"""
    try:
        if d.isoformat() in set(tariffs().get("holidays") or []):
            return True
    except Exception:
        pass
    return d in jp_holidays(d.year)


def is_holiday(pl, d):
    hd = pl.get("holiday") or {"sat": True, "sun": True, "national": True, "extra": []}
    wd = d.weekday()
    if (wd == 5 and hd.get("sat")) or (wd == 6 and hd.get("sun")):
        return True
    if hd.get("national") and is_jp_holiday(d):
        return True
    return d.strftime("%m-%d") in (hd.get("extra") or [])


def band_of(pl, ver, dt):
    """その時刻の単価（円/kWh）と時間帯の名前。段階料金（従量電灯）なら None"""
    en = ver.get("energy") or {}
    if en.get("type") != "tou":
        return None, None
    season = "other"
    for name, months in (pl.get("seasons") or {}).items():
        if dt.month in months:
            season = name
    hol = is_holiday(pl, dt.date())
    for b in en.get("bands") or []:
        when = b.get("when")
        ok = not when
        for w in when or []:
            days = w.get("days", "all")
            if days == "weekday" and hol or days == "holiday" and not hol:
                continue
            hours = w.get("hours", "rest")
            if hours == "rest" or dt.hour in hours:
                ok = True
                break
        if ok:
            r = b.get("rate")
            if isinstance(r, dict):
                r = r.get(season, r.get("other"))
            return float(r or 0), b.get("name")
    return 0.0, None


def surcharge_of(d):
    ym, val = d.strftime("%Y-%m"), 0.0
    for x in sorted(tariffs().get("surcharge") or [], key=lambda x: x["from"]):
        if x["from"] <= ym:
            val = float(x["yen"])
    return val


def subsidy_of(d):
    ym = d.strftime("%Y-%m")
    return next((float(x["yen"]) for x in tariffs().get("subsidy") or [] if x.get("month") == ym), 0.0)


# ---- 燃料費調整単価の自動取得（電力会社の公表資料を、家のサーバーが毎日確かめる） ----
# 関西電力：毎月の「燃料費調整単価のお知らせ」（PDF）の「電気供給条件（低圧）」（はぴｅタイムR などの自由料金のプラン。国の補助を差し引いた後）。
# 請求の「○月分」は前の月に使った分なので、1か月前の「使った月」の値として持つ。電力会社のサイトは GitHub などのサーバーからは読めないため、家から読む
FUEL_SOURCES = {"kepco": "https://kepco.jp/~/media/Files/KepcoJp/Customer/pdf/seido/{ym}.ashx"}
FUEL_AUTO_PATH = os.path.join(DIR, "fuel_auto.json")
fuel_data = load_json(FUEL_AUTO_PATH, {})   # {会社: {"by_usage_month": {...}, "checked": 時刻, "log": [...]}}
_FUEL_AMOUNT = r"[▲△\-−－]?\s*\d+\s*円\s*\d+\s*銭"


def _add_month(y, m, n):
    m += n
    while m > 12:
        y, m = y + 1, m - 12
    while m < 1:
        y, m = y - 1, m + 12
    return y, m


def _yen_text(txt):
    """「▲1円26銭」「0円86銭」→ 数字（円）"""
    t = re.sub(r"\s", "", txt)
    neg = t[:1] in ("▲", "△", "-", "−", "－")
    m = re.fullmatch(r"[▲△\-−－]?(\d+)円(\d+)銭", t)
    if not m:
        return None
    v = int(m.group(1)) + int(m.group(2)) / 100
    return round(-v if neg else v, 2)


def parse_kepco_fuel(text, bill_month):
    """お知らせの文字から「電気供給条件（低圧）」の bill_month 月分の 1kWh あたりの単価を読む。
    行の形：「10月分  12円84銭  0円86銭  0円86銭  53,500」（最初の15kWh までの1契約あたり・1kWh あたり・…）"""
    flat = text.replace("\u3000", " ")
    start = flat.find("電気供給条件")
    if start < 0:
        return None
    rest = flat[start:]
    ends = [i for i in (rest.find("特定小売供給約款", 10), rest.find("選択約款", 10)) if i > 0]
    sect = rest[: min(ends)] if ends else rest[:4000]
    for line in sect.splitlines():
        if re.search(rf"(^|\D){bill_month}\s*月分", line):
            nums = re.findall(_FUEL_AMOUNT, line)
            if nums:
                return _yen_text(nums[1] if len(nums) >= 2 else nums[0])
    return None


def _fetch_pdf_text(url):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) homepanel", "Accept": "application/pdf,*/*"})
    with urllib.request.urlopen(req, timeout=60) as r:
        data = r.read(5_000_000)
    if not data.startswith(b"%PDF"):
        return None
    import shutil
    import subprocess
    if not shutil.which("pdftotext"):
        raise RuntimeError("pdftotext がありません（セットアップの新しい版で入ります）")
    import tempfile
    with tempfile.NamedTemporaryFile(suffix=".pdf") as f:
        f.write(data)
        f.flush()
        p = subprocess.run(["pdftotext", "-layout", f.name, "-"], capture_output=True, timeout=60)
    return p.stdout.decode("utf-8", "replace")


def fuel_auto_tick(now=None, fetch=None):
    """1日1回、使っている電力会社のお知らせを読み、新しい月の燃料費調整単価を覚える。戻り値：新しく覚えた {使った月: 円}"""
    pr, _ = find_plan(conf.get("tariff_plan") or "")
    pid = (pr or {}).get("id")
    if pid not in FUEL_SOURCES:
        return {}
    now = now or datetime.now()
    rec = fuel_data.setdefault(pid, {"by_usage_month": {}})
    if time.time() - float(rec.get("checked") or 0) < 20 * 3600 and fetch is None:
        return {}
    rec["checked"] = time.time()
    fetch = fetch or _fetch_pdf_text
    known = dict(((pr.get("fuel") or {}).get("by_usage_month") or {}), **rec["by_usage_month"])
    new = {}
    errs = []
    # 今月分〜3か月先の分（お知らせは2か月ほど前に出る）
    for n in range(0, 4):
        y, m = _add_month(now.year, now.month, n)
        uy, um = _add_month(y, m, -1)
        key = f"{uy}-{um:02d}"
        try:
            text = fetch(FUEL_SOURCES[pid].format(ym=f"{y}{m:02d}"))
        except Exception as e:
            if key not in known:
                errs.append(f"{y}年{m}月分：{e}")
            continue
        if not text:
            continue  # まだ公表されていない
        v = parse_kepco_fuel(text, m)
        if key in known:
            # もう分かっている月で、読み方が合っているか確かめる（合わなければ、新しい月の値も使わない）
            if v is None or abs(v - float(known[key])) > 0.005:
                checked_bad = f"{y}年{m}月分を読むと {v} 円で、公表値の {known[key]} 円と合わないため、自動で読んだ値は使いません（お知らせの形が変わったようです）"
                errs.append(checked_bad)
                new = {}
                break
            continue
        if v is None or not -30 <= v <= 30:
            errs.append(f"{y}年{m}月分：お知らせの形が変わったようで、読めませんでした")
            continue
        new[key] = v
    if new:
        rec["by_usage_month"].update(new)
        log("燃料費調整単価を電力会社のお知らせから読みました：" + "、".join(f"{k[:4]}年{int(k[5:])}月に使った分 {v}円/kWh" for k, v in sorted(new.items())))
    rec["error"] = "；".join(errs) or None
    save_json(FUEL_AUTO_PATH, fuel_data)
    return new


def fuel_auto_loop():
    time.sleep(120)
    while True:
        try:
            fuel_auto_tick()
        except Exception as e:
            print("燃料費調整単価の自動取得でエラー:", e, flush=True)
        time.sleep(3600)


def adders_of(pr, dt):
    """1kWh あたりに足す額（再エネ賦課金＋燃料費調整−国の補助）と、燃料費調整が電力会社の公表値か"""
    ym = dt.strftime("%Y-%m")
    f = ((pr or {}).get("fuel") or {})
    auto = (f.get("by_usage_month") or {}).get(ym)
    if auto is None and (pr or {}).get("id") in fuel_data:
        auto = ((fuel_data[pr["id"]] or {}).get("by_usage_month") or {}).get(ym)
    if auto is not None:
        sub = 0.0 if f.get("includes_subsidy") else subsidy_of(dt)
        return surcharge_of(dt) + float(auto) - sub, float(auto), True
    fuel = float(conf.get("tariff_fuel") or 0)
    return surcharge_of(dt) + fuel - subsidy_of(dt), fuel, False


def discount_of(pl):
    on = set(conf.get("tariff_discounts") or [])
    return sum(float(d.get("pct") or 0) for d in pl.get("discounts") or [] if d.get("id") in on) / 100.0


def basic_of(pl, ver):
    b = ver.get("basic") or {}
    c = float(conf.get("tariff_contract") or 0)
    t = b.get("type")
    if t == "per_10a":
        return float(b["yen"]) * (c or 30) / 10
    if t in ("per_kva", "per_kw"):
        return float(b["yen"]) * (c or 6)
    if t == "kw_table":
        c = c or 10
        for lim, yen in b.get("table") or []:
            if c <= lim:
                return float(yen)
        return float((b.get("table") or [[0, 0]])[-1][1]) + (c - float(b.get("over_from", 0))) * float(b.get("per_kw_over", 0))
    if t in ("minimum", "fixed"):
        return float(b.get("yen") or 0)
    return 0.0


def cost_hours(hours):
    """時間ごとの記録（古い順、各 {h, buy, sell}）に、買った電気の料金（円）を付ける。段階料金は月の使用量の合計で決まる"""
    pr, pl = find_plan(conf.get("tariff_plan") or "")
    if not pl:
        return None
    sell_price = float(conf.get("tariff_sell") or 0)
    disc = discount_of(pl)
    months, cum = {}, {}
    for h in hours:
        try:
            dt = datetime.strptime(h["h"], "%Y-%m-%dT%H")
        except Exception:
            continue
        ver = plan_version(pl, dt.date())
        kwh = float(h.get("buy") or 0) / 1000
        ym = dt.strftime("%Y-%m")
        before = cum.get(ym, 0.0)
        cum[ym] = before + kwh
        rate, band = band_of(pl, ver, dt)
        en = ver.get("energy") or {}
        if rate is None:
            # 段階料金：月の合計がどの段にあるかで単価が変わる
            free = float((ver.get("basic") or {}).get("kwh") or 0) if (ver.get("basic") or {}).get("type") == "minimum" else 0.0
            yen, lo = 0.0, before
            hi = before + kwh
            low = free
            for lim, r in en.get("tiers") or []:
                top = float(lim) if lim is not None else 1e12
                a, b = max(lo, low), min(hi, top)
                if b > a:
                    yen += (b - a) * float(r)
                low = top
            rate = yen / kwh if kwh > 0 else next((float(r) for lim, r in en.get("tiers") or [] if lim is None or before < lim), 0.0)
            band = "段階料金"
        else:
            yen = kwh * rate
        yen *= (1 - disc)
        rate *= (1 - disc)
        add, _, _ = adders_of(pr, dt)
        yen += kwh * add
        h["yen"] = round(yen, 2)
        h["rate"] = round(rate + add, 2)
        h["band"] = band
        h["sell_yen"] = round(float(h.get("sell") or 0) / 1000 * sell_price, 2)
        m = months.setdefault(ym, {"kwh": 0.0, "energy_yen": 0.0, "sell_kwh": 0.0, "sell_yen": 0.0, "basic_yen": round(basic_of(pl, ver) * (1 - disc), 0)})
        m["kwh"] += kwh
        m["energy_yen"] += yen
        m["sell_kwh"] += float(h.get("sell") or 0) / 1000
        m["sell_yen"] += h["sell_yen"]
    for m in months.values():
        m["total_yen"] = round(m["energy_yen"] + m["basic_yen"])
        for k in ("kwh", "energy_yen", "sell_kwh", "sell_yen"):
            m[k] = round(m[k], 2)
    _, fuel_now, fuel_auto = adders_of(pr, datetime.now())
    return {"provider": pr.get("name"), "plan": pl.get("name"), "plan_id": pl.get("id"), "months": months,
            "fuel": fuel_now, "fuel_auto": fuel_auto, "discount_pct": round(disc * 100, 1), "sell_price": sell_price, "surcharge": surcharge_of(date.today()), "subsidy": subsidy_of(date.today()),
            "checked": pl.get("checked"), "updated": tariffs().get("updated")}


def cost_summary():
    """今日・今月の電気料金（ホーム画面用）"""
    ym = datetime.now().strftime("%Y-%m")
    with lock:
        hours = [dict(v, h=k) for k, v in sorted(energy["hours"].items()) if k.startswith(ym)]
    c = cost_hours(hours)
    if c is None:
        return None
    today = date.today().isoformat()
    th = [h for h in hours if h["h"].startswith(today)]
    pr, pl = find_plan(conf.get("tariff_plan") or "")
    now = datetime.now()
    rate, band = band_of(pl, plan_version(pl, now.date()), now)
    add, _, _ = adders_of(pr, now)
    m = c["months"].get(ym) or {}
    days_in = (date(now.year + (now.month == 12), now.month % 12 + 1, 1) - timedelta(days=1)).day
    return {"plan": f'{c["provider"]} {c["plan"]}', "today_yen": round(sum(h.get("yen", 0) for h in th)),
            "today_kwh": round(sum(float(h.get("buy") or 0) for h in th) / 1000, 2),
            "today_sell_yen": round(sum(h.get("sell_yen", 0) for h in th)),
            "today_sell_kwh": round(sum(float(h.get("sell") or 0) for h in th) / 1000, 2),
            "today_net_yen": round(sum(h.get("yen", 0) - h.get("sell_yen", 0) for h in th)),
            "month_net_yen": round((m.get("total_yen") or 0) - m.get("sell_yen", 0)) if m else None,
            "month_sell_kwh": m.get("sell_kwh"),
            "month_yen": m.get("total_yen"), "month_kwh": m.get("kwh"), "month_sell_yen": round(m.get("sell_yen", 0)),
            "month_estimate_yen": round((m.get("energy_yen", 0) / max(1, now.day - 1 + now.hour / 24)) * days_in + m.get("basic_yen", 0)) if m else None,
            "rate_now": round(rate * (1 - discount_of(pl)) + add, 2) if rate is not None else None,
            "band_now": band}


# ================= 月ごとの電気代（比べる用） =================
# 時間ごとの記録（40日分）から月ごとの電気代・売電額をまとめて energy["months"] に残す（月が終わったら固定）。
# サーバーを入れる前の月は、Home Assistant のエネルギーの記録（長期統計・1時間ごと）から同じ料金表で計算する（energy["months_ha"]）。
def _month_row(ym, m, hs, src, partial):
    gen = sum(float(h.get("gen") or 0) for h in hs) / 1000
    use = sum(float(h.get("use") or 0) for h in hs) / 1000
    if use <= 0:
        use = max(0.0, m.get("kwh", 0) + gen - m.get("sell_kwh", 0))
    days = len({h["h"][:10] for h in hs})
    return {"ym": ym, "buy_kwh": round(m.get("kwh", 0), 1), "sell_kwh": round(m.get("sell_kwh", 0), 1), "gen_kwh": round(gen, 1),
            "use_kwh": round(use, 1), "energy_yen": round(m.get("energy_yen", 0)), "basic_yen": round(m.get("basic_yen", 0)),
            "total_yen": round(m.get("total_yen", 0)), "sell_yen": round(m.get("sell_yen", 0)),
            "net_yen": round(m.get("total_yen", 0) - m.get("sell_yen", 0)), "src": src, "partial": partial, "days": days}


def months_from_hours(hours, src="server"):
    """時間ごとの記録（{h, buy, sell, gen, use}）から月ごとの行。月の初めの記録が無い月は partial"""
    hours = [dict(h) for h in hours]
    c = cost_hours(hours)
    if not c:
        return {}
    first = hours[0]["h"] if hours else ""
    out = {}
    for ym, m in c["months"].items():
        hs = [h for h in hours if h["h"].startswith(ym)]
        out[ym] = _month_row(ym, m, hs, src, first > ym + "-01T00")
    return out


def update_months():
    with lock:
        allh = [dict(v, h=k) for k, v in sorted(energy["hours"].items())]
    rows = months_from_hours(allh)
    if not rows:
        return
    with lock:
        ms = energy.setdefault("months", {})
        for ym, r in rows.items():
            old = ms.get(ym)
            # 固定した月（初めから記録がある月）を、記録が欠けた計算で上書きしない
            if old and not old.get("partial") and r.get("partial"):
                continue
            ms[ym] = r
        for k in sorted(ms)[:-MONTHS_KEEP]:
            del ms[k]
        save_json(ENERGY_PATH, energy)


def _energy_stat_ids(prefs):
    """Home Assistant のエネルギーの設定から、買った・売った・発電の統計の ID"""
    buy, sell, gen = [], [], []
    for src in (prefs or {}).get("energy_sources") or []:
        t = src.get("type")
        if t == "grid":
            for f in src.get("flow_from") or []:
                if f.get("stat_energy_from"):
                    buy.append(f["stat_energy_from"])
            for f in src.get("flow_to") or []:
                if f.get("stat_energy_to"):
                    sell.append(f["stat_energy_to"])
            if src.get("stat_energy_from"):
                buy.append(src["stat_energy_from"])
            if src.get("stat_energy_to"):
                sell.append(src["stat_energy_to"])
        elif t == "solar" and src.get("stat_energy_from"):
            gen.append(src["stat_energy_from"])
    return buy, sell, gen


MONTHS_BACK = 25     # Home Assistant の記録から読む月の数（今月＋2年前の同じ月まで）
MONTHS_KEEP = 37     # 残しておく月の数（3年分）


def ha_month_backfill(now=None, request=None):
    """Home Assistant の長期統計（1時間ごと）から、直近25か月（2年前の同じ月まで）の月ごとの電気代を計算して残す（1日1回）。
    計算できた前の月は残し、次からは読まない（記録が無かった月は1日1回だけ確かめ直す）"""
    request = request or ha_ws_request
    now = now or datetime.now()
    prefs, = request([{"type": "energy/get_prefs"}])
    buy_ids, sell_ids, gen_ids = _energy_stat_ids(prefs)
    if not buy_ids:
        raise RuntimeError("Home Assistant のエネルギーの設定に、買った電気（グリッドからの電力量）がありません")
    with lock:
        have = dict(energy.get("months_ha") or {})
    y, m = now.year, now.month
    months = []
    for _ in range(MONTHS_BACK):
        months.append((y, m))
        y, m = (y - 1, 12) if m == 1 else (y, m - 1)
    cur = now.strftime("%Y-%m")
    out = {}
    for (y, m) in reversed(months):
        ym = f"{y:04d}-{m:02d}"
        old = have.get(ym)
        if old and ym != cur and old.get("complete"):
            continue
        start = datetime(y, m, 1)
        end = datetime(y + (m == 12), m % 12 + 1, 1)
        res, = request([{"type": "recorder/statistics_during_period", "start_time": start.astimezone().isoformat(),
                         "end_time": end.astimezone().isoformat(), "statistic_ids": buy_ids + sell_ids + gen_ids,
                         "period": "hour", "types": ["change"], "units": {"energy": "kWh"}}], timeout=90)
        hours = {}
        for sid, rows in (res or {}).items():
            key = "buy" if sid in buy_ids else "sell" if sid in sell_ids else "gen"
            for r in rows or []:
                st = r.get("start")
                ts = st / 1000 if isinstance(st, (int, float)) else datetime.fromisoformat(str(st).replace("Z", "+00:00")).timestamp()
                hk = datetime.fromtimestamp(ts).strftime("%Y-%m-%dT%H")
                h = hours.setdefault(hk, {"h": hk, "buy": 0.0, "sell": 0.0, "gen": 0.0, "use": 0.0})
                h[key] += max(0.0, float(r.get("change") or 0)) * 1000
        if not hours:
            continue
        rows = months_from_hours([hours[k] for k in sorted(hours)], src="ha")
        r = rows.get(ym)
        if r:
            r["partial"] = min(hours) > ym + "-01T01"
            r["complete"] = ym != cur
            r["at"] = int(time.time())
            out[ym] = r
    with lock:
        mh = energy.setdefault("months_ha", {})
        mh.update(out)
        for k in sorted(mh)[:-MONTHS_KEEP]:
            del mh[k]
        save_json(ENERGY_PATH, energy)
    return out


months_state = {"backfill_at": 0, "backfill_error": None, "running": False}


def run_month_backfill():
    """Home Assistant の記録から読む（同時に2つは動かさない）。読めた月の数"""
    with lock:
        if months_state.get("running"):
            return None
        months_state["running"] = True
    try:
        months_state["backfill_at"] = time.time()
        out = ha_month_backfill()
        months_state["backfill_error"] = None
        return len(out)
    except Exception as e:
        months_state["backfill_error"] = str(e)
        print("Home Assistant の記録からの月ごとの電気代でエラー:", e, flush=True)
        return None
    finally:
        months_state["running"] = False


_YM_RE = re.compile(r"^(\d{4})-(\d{2})$")


def set_manual_month(b, now=None):
    """検針票などから、記録の無い月の電気代・売電額を手で入れる（消すときは delete）"""
    now = now or datetime.now()
    ym = str(b.get("ym") or "")
    mm = _YM_RE.match(ym)
    if not mm or not 1 <= int(mm.group(2)) <= 12:
        raise ValueError("月は 2025-04 の形で選んでください")
    y, m = int(mm.group(1)), int(mm.group(2))
    if (y, m) > (now.year, now.month) or (now.year - y) * 12 + (now.month - m) > 60:
        raise ValueError("入れられるのは、今月から5年前までです")
    with lock:
        man = energy.setdefault("months_manual", {})
        if b.get("delete"):
            man.pop(ym, None)
            save_json(ENERGY_PATH, energy)
            return None

        def num(k, hi, need=False):
            v = b.get(k)
            if v in (None, ""):
                if need:
                    raise ValueError("電気代を入れてください")
                return None
            if isinstance(v, bool) or not isinstance(v, (int, float, str)):
                raise ValueError(f"{k} は数字で入れてください")
            try:
                v = float(v)
            except ValueError:
                raise ValueError(f"{k} は数字で入れてください")
            if not 0 <= v <= hi:
                raise ValueError(f"{k} は 0〜{hi:,.0f} の範囲で入れてください")
            return v
        total = num("total_yen", 1_000_000, True)
        sell = num("sell_yen", 1_000_000) or 0.0
        r = {"ym": ym, "total_yen": int(round(total)), "sell_yen": int(round(sell)),
             "net_yen": int(round(total - sell)), "src": "manual", "at": int(time.time())}
        for k in ("buy_kwh", "sell_kwh"):
            v = num(k, 100_000)
            if v is not None:
                r[k] = round(v, 1)
        man[ym] = r
        for k in sorted(man)[:-61]:
            del man[k]
        save_json(ENERGY_PATH, energy)
        return r


def months_loop():
    while True:
        try:
            update_months()
        except Exception as e:
            print("月ごとの電気代でエラー:", e, flush=True)
        if time.time() - months_state["backfill_at"] > 86400 and conf.get("ha_token") and conf.get("tariff_plan"):
            run_month_backfill()
        time.sleep(1800)


def cost_months():
    """月ごとの電気代・売電額・差し引き（新しい月が先）。手で入れた月（検針票）があればそれを、
    なければサーバーの記録が月の初めからある月はそれを、なければ Home Assistant の記録"""
    with lock:
        srv = dict(energy.get("months") or {})
        ha = dict(energy.get("months_ha") or {})
        man = dict(energy.get("months_manual") or {})
    out = []
    for ym in sorted(set(srv) | set(ha) | set(man), reverse=True)[:MONTHS_KEEP]:
        a, b = srv.get(ym), ha.get(ym)
        pick = man.get(ym) or (a if a and not a.get("partial") else b if b else a)
        out.append(pick)
    c = cost_summary_safe() or {}
    return {"months": out, "plan": c.get("plan"), "sell_price": float(conf.get("tariff_sell") or 0),
            "month_estimate_yen": c.get("month_estimate_yen"), "backfill_error": months_state.get("backfill_error"),
            "backfill_running": bool(months_state.get("running")), "months_back": MONTHS_BACK}


def tariff_list():
    t = tariffs()
    out = [{"id": pr["id"], "name": pr["name"], "plans": [{"id": pl["id"], "name": pl["name"], "contract": pl.get("contract", "none"), "checked": pl.get("checked")}
                                                       for pl in pr.get("plans", [])]} for pr in t.get("providers", [])]
    pr, pl = find_plan(conf.get("tariff_plan") or "")
    detail = None
    if pl:
        ver = plan_version(pl, date.today())
        en = ver.get("energy") or {}
        if en.get("type") == "tou":
            detail = [{"name": b.get("name"), "rate": b.get("rate")} for b in en.get("bands") or []]
        else:
            detail = [{"name": (f"{lim}kWhまで" if lim else "それより上"), "rate": r} for lim, r in en.get("tiers") or []]
        _, fuel_now, fuel_auto = adders_of(pr, datetime.now())
        on = set(conf.get("tariff_discounts") or [])
        detail = {"bands": detail, "basic_yen": round(basic_of(pl, ver)), "from": ver.get("from"), "contract": pl.get("contract", "none"),
                  "note": pl.get("note"), "fuel": fuel_now, "fuel_auto": fuel_auto, "fuel_source": ((pr or {}).get("fuel") or {}).get("source"),
                  "fuel_fetch": {"supported": (pr or {}).get("id") in FUEL_SOURCES,
                                 "checked": (fuel_data.get((pr or {}).get("id")) or {}).get("checked"),
                                 "error": (fuel_data.get((pr or {}).get("id")) or {}).get("error"),
                                 "months": dict(sorted(dict(((pr or {}).get("fuel") or {}).get("by_usage_month") or {},
                                                            **((fuel_data.get((pr or {}).get("id")) or {}).get("by_usage_month") or {})).items())[-4:])},
                  "discounts": [dict(d, on=d.get("id") in on) for d in pl.get("discounts") or []]}
    return {"providers": out, "note": t.get("note"), "updated": t.get("updated"), "current": detail,
            "surcharge": surcharge_of(date.today()), "subsidy": subsidy_of(date.today())}


def energy_report(days):
    days = max(1, min(40, int(days)))
    start = (datetime.now() - timedelta(days=days - 1)).strftime("%Y-%m-%dT00")
    dstart = start[:10]
    with lock:
        allh = [dict(v, h=k) for k, v in sorted(energy["hours"].items())]
        daily = {k: dict(v) for k, v in sorted(energy.get("days", {}).items()) if k >= dstart}
    # 料金は月の初めから順に計算する（段階料金のため）
    first = start[:7]
    cost = cost_hours([h for h in allh if h["h"][:7] >= first])
    hours = [h for h in allh if h["h"] >= start]
    if cost:
        for h in hours:
            d = daily.setdefault(h["h"][:10], {})
            d["yen"] = round(d.get("yen", 0) + h.get("yen", 0), 2)
            d["sell_yen"] = round(d.get("sell_yen", 0) + h.get("sell_yen", 0), 2)
    return {"hours": hours, "days": days, "daily": daily, "cost": cost}


# ---- 日ごとの天気・気温（Open-Meteo。過去2日と今日・明日。3時間ごとに更新して保存） ----
def weather_loop():
    while True:
        try:
            lat, lon = conf.get("lat"), conf.get("lon")
            if lat is not None and lon is not None:
                q = urllib.parse.urlencode({"latitude": lat, "longitude": lon, "timezone": "Asia/Tokyo", "past_days": 2, "forecast_days": 2,
                                            "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_sum,sunshine_duration"})
                with urllib.request.urlopen("https://api.open-meteo.com/v1/forecast?" + q, timeout=20) as r:
                    j = json.load(r).get("daily", {})
                with lock:
                    days = energy.setdefault("days", {})
                    for i, d in enumerate(j.get("time", [])):
                        day = days.setdefault(d, {})
                        pick = lambda k: (j.get(k) or [None] * 99)[i]
                        day["weather_code"] = pick("weather_code")
                        day["tmax"] = pick("temperature_2m_max")
                        day["tmin"] = pick("temperature_2m_min")
                        day["rain_mm"] = pick("precipitation_sum")
                        sun = pick("sunshine_duration")
                        day["sun_h"] = round(sun / 3600, 1) if sun is not None else None
                    cut = (date.today() - timedelta(days=60)).isoformat()
                    for k in [k for k in days if k < cut]:
                        del days[k]
                    save_json(ENERGY_PATH, energy)
        except Exception as e:
            print("天気の記録でエラー:", e, flush=True)
        time.sleep(3 * 3600)


# ================= エアコンの自動温度調整（Home Assistant 経由） =================
climate_state = {}


def ha_req(method, path, body=None):
    base = ha_base_url()
    tok = conf.get("ha_token") or ""
    if not base or not tok:
        raise RuntimeError("Home Assistant のトークンが登録されていません（アプリの「エアコンの自動温度調整」で登録してください）")
    req = urllib.request.Request(base + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Authorization": "Bearer " + tok, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as r:
        t = r.read().decode("utf-8", "replace")
        return json.loads(t) if t else None


def ha_state(eid):
    return ha_req("GET", "/api/states/" + eid)


def ha_call(domain, service, data):
    return ha_req("POST", f"/api/services/{domain}/{service}", data)


def climate_tick():
    if not conf.get("climate_enabled"):
        for cs in climate_state.values():
            cs["status"] = "自動温度調整は全体がオフです"
        return
    now = time.time()
    for r in conf.get("climate_rules") or []:
        eid = r.get("entity")
        if not eid:
            continue
        cs = climate_state.setdefault(eid, {"actions": [], "temps": [], "last_cmd": 0, "last_mode": None, "last_target": None,
                                            "manual_until": 0, "out_since": 0, "boost": 0, "by_us": False})
        if not r.get("enabled"):
            cs["status"] = "この部屋の自動温度調整はオフです"
            continue
        try:
            ac = ha_state(eid)
            src = r.get("source") or ""
            if src:
                sv = ha_state(src)
                temp = float(sv["state"]) if sv and sv.get("state") not in ("unknown", "unavailable", None) else None
                src_name = (sv.get("attributes") or {}).get("friendly_name", src) if sv else src
            else:
                temp = (ac.get("attributes") or {}).get("current_temperature")
                src_name = "エアコンの室温"
        except Exception as e:
            cs["status"] = f"Home Assistant から読めませんでした：{e}"
            continue
        a = ac.get("attributes") or {}
        mode, target = ac.get("state"), a.get("temperature")
        cs.update(name=a.get("friendly_name", eid), mode=mode, target=target, temp=temp, source_name=src_name, at=now)
        if temp is None:
            cs["status"] = f"温度（{src_name}）が読めません"
            continue
        temp = float(temp)
        cs["temps"] = [p for p in cs["temps"] if p[0] > now - 86400]
        if not cs["temps"] or now - cs["temps"][-1][0] >= 600:
            cs["temps"].append([now, temp, mode, target])
        # 人（アプリ・リモコン・Home Assistant）が操作したら、しばらくその設定を優先する。
        # 以前は「このサーバーが操作したあと」に変わったときだけ気づいていたため、人が切ってもすぐに入れ直すことがあった
        seen = cs.get("seen")
        changed = seen is not None and (mode != seen[0] or (target is not None and seen[1] is not None and target != seen[1]))
        cs["seen"] = [mode, target]
        if changed and not (cs["last_cmd"] and now - cs["last_cmd"] < 90):
            mins = 120 if mode == "off" else 30
            cs["manual_until"] = now + mins * 60
            cs["last_cmd"] = 0
            cs["by_us"] = False
            what = "止められた" if mode == "off" else "操作された"
            cs["actions"] = ([[now, f"手で{what}ので{mins // 60 if mins >= 60 else mins}{'時間' if mins >= 60 else '分'}はそのままにします"]] + cs["actions"])[:50]
            log(f"温度調整：{cs.get('name') or eid} が手で{what}ので、{mins}分間は自動で動かしません")
        if now < cs["manual_until"]:
            cs["status"] = f"いま {temp:.1f}℃（{src_name}）・手で操作されたので {datetime.fromtimestamp(cs['manual_until']).strftime('%H:%M')} まではそのままにしています"
            continue
        lo, hi = float(r.get("min", 20)), float(r.get("max", 27))
        modes = a.get("hvac_modes") or ["cool", "heat", "off"]

        def cmd(new_mode, new_target, what):
            if cs["last_cmd"] and now - cs["last_cmd"] < 300:
                return
            if new_mode is None:
                ha_call("climate", "turn_off", {"entity_id": eid})
            else:
                if mode != new_mode:
                    ha_call("climate", "set_hvac_mode", {"entity_id": eid, "hvac_mode": new_mode})
                if new_target is not None and target != new_target:
                    ha_call("climate", "set_temperature", {"entity_id": eid, "temperature": new_target})
            cs["last_cmd"], cs["last_mode"] = now, new_mode or "off"
            cs["last_target"] = new_target if new_target is not None else target
            msg = f"{what}（{temp:.1f}℃・{src_name}）"
            cs["actions"] = ([[now, msg]] + cs["actions"])[:50]
            log(f"温度調整：{cs['name']} を{msg}")

        try:
            if temp > hi + 0.5 and r.get("cool", True) and "cool" in modes:
                cs["out_since"] = cs["out_since"] or now
                if src and now - cs["out_since"] > 1200 and cs["boost"] < 3 and mode == "cool":
                    cs["boost"] += 1
                    cs["out_since"] = now
                t = hi - cs["boost"]
                cmd("cool", t, f"冷房 {t:g}℃ にしました")
                cs["by_us"] = True
                cs["status"] = f"いま {temp:.1f}℃（{src_name}）：上限 {hi:g}℃ を超えたので冷房中（設定 {t:g}℃）"
            elif temp < lo - 0.5 and r.get("heat", True) and "heat" in modes:
                cs["out_since"] = cs["out_since"] or now
                if src and now - cs["out_since"] > 1200 and cs["boost"] < 3 and mode == "heat":
                    cs["boost"] += 1
                    cs["out_since"] = now
                t = lo + cs["boost"]
                cmd("heat", t, f"暖房 {t:g}℃ にしました")
                cs["by_us"] = True
                cs["status"] = f"いま {temp:.1f}℃（{src_name}）：下限 {lo:g}℃ を下回ったので暖房中（設定 {t:g}℃）"
            else:
                cs["out_since"] = 0
                cs["boost"] = 0
                if r.get("off") and cs["by_us"] and mode != "off" and abs(temp - (lo + hi) / 2) <= (hi - lo) / 4:
                    cmd(None, None, "止めました（範囲の真ん中に戻ったため）")
                    cs["by_us"] = False
                cs["status"] = f"いま {temp:.1f}℃（{src_name}）：範囲（{lo:g}〜{hi:g}℃）の中です"
        except Exception as e:
            cs["status"] = f"エアコンを操作できませんでした：{e}"


# ================= 機器のタイマー（「1時間後に切る」「6時半に暖房」など。Home Assistant 経由で操作） =================
TIMERS_PATH = os.path.join(DIR, "device_timers.json")
device_timers = load_json(TIMERS_PATH, [])
ACTION_NAME = {"turn_on": "つける", "turn_off": "切る", "toggle": "切り替える"}
HVAC_NAME = {"cool": "冷房", "heat": "暖房", "dry": "除湿", "fan_only": "送風", "auto": "自動", "heat_cool": "自動", "off": "停止"}


def timer_label(t):
    a = t.get("action")
    if a == "set_hvac_mode":
        mode = (t.get("data") or {}).get("hvac_mode")
        temp = (t.get("data") or {}).get("temperature")
        if mode == "off":
            return "止める"
        return HVAC_NAME.get(mode, mode or "") + (f" {temp:g}℃" if isinstance(temp, (int, float)) else "") + "にする"
    return ACTION_NAME.get(a, a or "")


def run_device_timer(t):
    eid = t["entity"]
    domain = eid.split(".")[0]
    a = t.get("action")
    data = dict(t.get("data") or {})
    if is_el_entity(eid):
        return el_call(eid, a, data)
    if a == "set_hvac_mode":
        temp = data.pop("temperature", None)
        if data.get("hvac_mode") == "off":
            ha_call("climate", "turn_off", {"entity_id": eid})
        else:
            ha_call("climate", "set_hvac_mode", {"entity_id": eid, "hvac_mode": data.get("hvac_mode")})
            if temp is not None:
                ha_call("climate", "set_temperature", {"entity_id": eid, "temperature": temp})
    else:
        svc_domain = "homeassistant" if domain in ("switch", "light", "fan", "input_boolean", "climate", "cover", "media_player") else domain
        ha_call(svc_domain, a, {"entity_id": eid})


# ================= ECHONET Lite の機器を、このサーバーから操作する =================
# アプリでは ECHONET Lite の機器を「climate.el_192_168_1_50_013001」のような ID で表示している（Home Assistant には無い機器）。
# スケジュール・オートメーションは Home Assistant が動かすので、その操作は Home Assistant のイベント「homepanel_el」として送り、
# このサーバーが受け取って ECHONET Lite で機器に送る。まとめて操作・機器のタイマーも同じ関数を使う。
EL_MODE = {"auto": 0x41, "heat_cool": 0x41, "cool": 0x42, "heat": 0x43, "dry": 0x44, "fan_only": 0x45}
EL_FAN = {"auto": 0x41, "1": 0x31, "2": 0x32, "3": 0x33, "4": 0x34, "5": 0x35, "6": 0x36, "7": 0x37, "8": 0x38, "low": 0x31, "medium": 0x34, "high": 0x38}
EL_ID = re.compile(r"^(climate|light|switch|cover|fan)\.el_(\d{1,3})_(\d{1,3})_(\d{1,3})_(\d{1,3})_([0-9a-f]{6})$")


def is_el_entity(eid):
    """ECHONET Lite の機器の ID で、家の中のアドレスのもの"""
    try:
        el_target(eid)
        return True
    except ValueError:
        return False


def el_target(eid):
    m = EL_ID.match(str(eid or ""))
    if not m:
        raise ValueError("ECHONET Lite の機器の ID ではありません")
    ip = ".".join(m.group(i) for i in range(2, 6))
    if not (ip.startswith("192.168.") or ip.startswith("10.") or re.match(r"^172\.(1[6-9]|2\d|3[01])\.", ip)):
        raise ValueError("家の中の機器だけ操作できます")
    return m.group(1), ip, m.group(6).upper()


# ---- 「名乗って」の依頼（ECHONET Lite のインスタンスリスト通知要求：0x63 / EPC 0xD5） ----
el_rescue_state = {"last": 0, "sent": [], "error": None}


def el_rescue_targets():
    """名乗らせる相手：アプリで登録したエアコン（0x0130。el_rescue_all ならすべての機器）と、設定で足した IP。家の中の IP だけ"""
    ips = []
    every_kind = bool(conf.get("el_rescue_all"))
    for d in conf.get("el_devices") or []:
        m = EL_ID.match(str(d.get("id") or "")) if isinstance(d, dict) else None
        if m and (every_kind or m.group(6).lower().startswith("0130")):
            ips.append(".".join(m.group(i) for i in range(2, 6)))
    ips += [str(x) for x in conf.get("el_known_ips") or []]
    ips += [str(x) for x in conf.get("el_rescue_ips") or []]
    ok = []
    for ip in ips:
        if re.fullmatch(r"(192\.168|10\.\d{1,3})\.\d{1,3}\.\d{1,3}", ip) and ip not in ok:
            ok.append(ip)
    return ok


def el_rescue_frame(tid):
    # EHD 1081 / TID / SEOJ 05FF01（コントローラ）/ DEOJ 0EF001（ノードプロファイル）/ ESV 0x63 / OPC 1 / EPC D5 / PDC 0
    return bytes.fromhex("1081") + int(tid & 0xFFFF).to_bytes(2, "big") + bytes.fromhex("05ff010ef0016301d500")


def el_rescue_tick(now=None, sender=None, force=False, sleep=time.sleep):
    if not conf.get("el_rescue", True) and not force:
        return []
    now = now or time.time()
    every = max(1.0, min(30.0, float(conf.get("el_rescue_min") or 3))) * 60
    if now - el_rescue_state["last"] < every and not force:
        return []
    el_rescue_state["last"] = now
    targets = el_rescue_targets()
    if not targets:
        return []
    sent = []
    try:
        if sender is None:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.settimeout(1)
            sender = lambda data, ip: sock.sendto(data, (ip, 3610))
        # UDP は届かないことがあるので、決めた回数（1〜3回）、2秒あけて送る
        rep = max(1, min(3, int(conf.get("el_rescue_repeat") or 1)))
        el_rescue_state["error"] = None
        for k in range(rep):
            if k:
                sleep(2)
            for i, ip in enumerate(targets):
                try:
                    sender(el_rescue_frame(int(now) + i + k * 100), ip)
                    if ip not in sent:
                        sent.append(ip)
                except OSError as e:
                    el_rescue_state["error"] = f"{ip}: {e}"
    finally:
        try:
            sock.close()
        except Exception:
            pass
    el_rescue_state["sent"] = sent
    return sent


# ---- つけっぱなしのお知らせ ----
RUN_ALERT_DOMAINS = ("climate", "switch", "light", "fan", "humidifier", "media_player", "input_boolean", "water_heater")
run_alert_state = {"sent": {}, "last": {}}


def _is_running(st):
    s_ = (st or {}).get("state")
    return bool(s_) and s_ not in ("off", "unavailable", "unknown", "idle", "standby", "paused", "closed")


def _parse_ha_time(v):
    try:
        return datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp()
    except Exception:
        return None


def run_alert_tick(now=None):
    """決めた時間より長く続けて動いている機器を、1回だけ知らせる（止まったら、次に動いたときにまた知らせる）。
    続けて動いている時間は、Home Assistant の「状態が変わった時刻」から数えるので、サーバーを再起動しても数え直さない"""
    items = [x for x in conf.get("run_alerts") or [] if isinstance(x, dict) and x.get("entity")]
    if not items or not conf.get("ha_token"):
        return []
    now = now or time.time()
    sent = []
    for it in items:
        eid = it["entity"]
        try:
            st = ha_state(eid)
        except Exception as e:
            run_alert_state["last"][eid] = {"error": str(e)[:80]}
            continue
        if not _is_running(st):
            run_alert_state["sent"].pop(eid, None)
            run_alert_state["last"][eid] = {"running": False}
            continue
        since = _parse_ha_time(st.get("last_changed")) or now
        hours = max(0.25, min(48.0, float(it.get("hours") or 2)))
        run_h = (now - since) / 3600
        run_alert_state["last"][eid] = {"running": True, "since": since, "hours": round(run_h, 2)}
        if run_h >= hours and run_alert_state["sent"].get(eid) != since:
            run_alert_state["sent"][eid] = since
            name = it.get("name") or (st.get("attributes") or {}).get("friendly_name") or eid
            mode = {"cool": "冷房", "heat": "暖房", "dry": "除湿", "fan_only": "送風", "heat_cool": "自動", "auto": "自動"}.get(st.get("state"), "")
            msg = (f"{name}{'（' + mode + '）' if mode else ''}が {datetime.fromtimestamp(since).strftime('%H:%M')} から "
                   f"{run_h:.1f}時間 続けて動いています（お知らせの目安 {hours:g}時間）。消し忘れていないか確かめてください。")
            log("つけっぱなし：" + msg)
            ss_notify_send(f"⏰ {name}がつけっぱなしです", msg)
            sent.append(eid)
    return sent


# ================= 目標の時刻に、目標の温度に（電気代がいちばん安くなるように、つける時刻と温度を決める） =================
# 決めた時刻（例：18:00）に、部屋を決めた温度（例：26℃）にする。
# 外の気温（予報）・いまの室温・電気の単価（時間帯）・昼の余る電気（予報）から、15分ごとに「つける時刻」と「設定温度」の組み合わせを試算し、
# 目標の時刻に間に合うもののうち、電気代がいちばん安いものを選ぶ（余る電気で使う分は、売電できたはずの金額で数える）。
# 動かしたあとに人が操作したら、その日はもう触らない。目標の時刻が来ても切らない。
PRECOND_LEARN_PATH = os.path.join(DIR, "precond_learn.json")
precond_learn = load_json(PRECOND_LEARN_PATH, {})
precond_state = {}
_wx_cache = {"at": 0, "temp": {}, "irr": {}}
SLOT_H = 0.25
PRECOND_DEFAULT_RATE = {"cool": 3.0, "heat": 4.0}   # 1時間に何℃動かせるか（はじめの目安。動かすたびに学習する）
PRECOND_TAU_H = 6.0                                 # 止めているときに、室温が外の気温へ近づく速さ（時定数・時間）


def clean_precond(v):
    if not isinstance(v, list) or len(v) > 12:
        return None
    out = []
    for r in v:
        if not isinstance(r, dict) or not re.fullmatch(r"climate\.[a-z0-9_]+", str(r.get("entity", ""))):
            return None
        if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", str(r.get("time", ""))):
            return None
        src = str(r.get("source") or "")
        if src and not re.fullmatch(r"sensor\.[a-z0-9_]+", src):
            return None
        days = [int(d) for d in r.get("days") or [0, 1, 2, 3, 4, 5, 6] if str(d).isdigit() and 0 <= int(d) <= 6]
        out.append({"id": str(r.get("id") or uuid.uuid4().hex[:8])[:16], "entity": r["entity"], "name": str(r.get("name") or "")[:30],
                    "enabled": bool(r.get("enabled", True)), "mode": r.get("mode") if r.get("mode") in ("auto", "cool", "heat") else "auto",
                    "time": r["time"], "temp": max(16.0, min(30.0, round(float(r.get("temp") or 25) * 2) / 2)),
                    "days": sorted(set(days)), "early_min": max(30, min(240, int(r.get("early_min") or 120))),
                    "adjust": max(0, min(2, int(r.get("adjust") if r.get("adjust") is not None else 1))),
                    "power_kw": max(0.3, min(3.0, float(r.get("power_kw") or 0.9))), "source": src,
                    "notify": bool(r.get("notify", False)),
                    # 祝日は動かさない（はじめは、平日だけの設定ならオン）
                    "holiday_skip": bool(r["holiday_skip"]) if "holiday_skip" in r else set(days) <= {0, 1, 2, 3, 4}})
    return out


def _wx_refresh():
    """1時間ごとの外の気温と日射量（今日・明日）。1時間に1回だけ読む"""
    if time.time() - _wx_cache["at"] < 3600:
        return
    lat, lon = conf.get("lat"), conf.get("lon")
    if lat is None or lon is None:
        raise RuntimeError("自宅の位置がサーバーに登録されていません")
    q = urllib.parse.urlencode({"latitude": lat, "longitude": lon, "timezone": "Asia/Tokyo", "forecast_days": 2, "hourly": "temperature_2m"})
    with urllib.request.urlopen("https://api.open-meteo.com/v1/forecast?" + q, timeout=20) as r:
        h = json.load(r).get("hourly") or {}
    temp = {t[:13]: float(v) for t, v in zip(h.get("time") or [], h.get("temperature_2m") or []) if v is not None}
    irr = {}
    try:
        hh = _om_hourly(lat, lon, 0, 2)
        for t in hh.get("time") or []:
            pass
        per = {}
        for m_, _w in FC_MODELS:
            vals = hh.get(f"global_tilted_irradiance_{m_}") or hh.get(f"shortwave_radiation_{m_}")
            for t, v in zip(hh.get("time") or [], vals or []):
                if v is not None:
                    per.setdefault(t[:13], {})[m_] = float(v) / 1000.0
        for k, pm in per.items():
            mean, low = _blend(pm)
            if mean is not None:
                irr[k] = 0.7 * mean + 0.3 * low
    except Exception as e:
        print("日射量の予報（エアコンの試算用）でエラー:", e, flush=True)
    _wx_cache.update(at=time.time(), temp=temp, irr=irr)


def _usual_use_kw(hour):
    with lock:
        vals = {}
        for k, v in energy["hours"].items():
            if int(k[11:13]) == hour:
                vals[k[:10]] = float(v.get("use") or 0) / 1000
    recent = [v for d, v in sorted(vals.items())[-8:] if d != date.today().isoformat()][-7:]
    return sum(recent) / len(recent) if recent else 0.6


def precond_inputs(start_dt, end_dt):
    """試算に使う 15分ごとの値：外の気温・電気の単価（円/kWh）・余る電気の見込み（kW）"""
    _wx_refresh()
    pr, pl = find_plan(conf.get("tariff_plan") or "")
    sell = float(conf.get("tariff_sell") or 0)
    k, _ = pv_factor()
    slots = []
    t = start_dt
    while t < end_dt:
        key = t.strftime("%Y-%m-%dT%H")
        tout = _wx_cache["temp"].get(key)
        if tout is None:
            tout = next((v for kk, v in sorted(_wx_cache["temp"].items()) if kk >= key), 20.0)
        rate = None
        if pl:
            r, _b = band_of(pl, plan_version(pl, t.date()), t)
            if r is not None:
                add, _x, _y = adders_of(pr, t)
                rate = r * (1 - discount_of(pl)) + add
        if rate is None:
            rate = 31.0
        surplus = max(0.0, k * _wx_cache["irr"].get(key, 0.0) - _usual_use_kw(t.hour))
        slots.append({"t": t, "tout": tout, "price": rate, "sell": sell, "surplus": surplus})
        t += timedelta(hours=SLOT_H)
    return slots


def _slot_cost(kwh, sl):
    """その15分の電気代。余る電気で足りる分は、売電できたはずの金額で数える"""
    cover = min(kwh, sl["surplus"] * SLOT_H)
    return cover * sl["sell"] + (kwh - cover) * sl["price"]


def precond_simulate(tin, target, mode, slots, start_i, deep, switch_i, rate, power_kw):
    """start_i の枠でつけ、switch_i の枠までは target∓deep、そのあとは target にする。終わりの室温・電力量・電気代"""
    sign = -1 if mode == "cool" else 1
    T, kwh, yen = tin, 0.0, 0.0
    for i, sl in enumerate(slots):
        tout = sl["tout"]
        if i < start_i:
            T += (tout - T) * (SLOT_H / PRECOND_TAU_H)
            continue
        sp = target + sign * deep if i < switch_i else target
        need = (T - sp) if mode == "cool" else (sp - T)
        hold = power_kw * max(0.15, min(0.8, abs(tout - sp) / 15.0))
        r = rate * max(0.6, min(1.0, 1 - 0.02 * max(0.0, abs(tout - sp) - 8)))
        if need > 0.05:
            step = min(need, r * SLOT_H)
            frac = step / (r * SLOT_H)
            T += -step if mode == "cool" else step
            e = (power_kw * frac + hold * (1 - frac)) * SLOT_H
        else:
            # 設定より涼しい（暖かい）ときは、外の気温へ近づくまで、ほとんど電気を使わない
            drift = (tout - T) * (SLOT_H / PRECOND_TAU_H)
            if (mode == "cool" and T + drift <= sp) or (mode == "heat" and T + drift >= sp):
                T += drift
                e = 0.05 * SLOT_H
            else:
                T = sp
                e = hold * SLOT_H
        kwh += e
        yen += _slot_cost(e, sl)
    return T, kwh, yen


def precond_plan(rule, tin, slots, now_i=0, learn=None):
    """いちばん安い組み合わせ。slots は今から目標の時刻までの15分ごと（最後の枠の終わりが目標の時刻）"""
    target = float(rule["temp"])
    n = len(slots)
    if n == 0:
        return None
    mode = rule.get("mode") or "auto"
    if mode == "auto":
        tout_end = slots[-1]["tout"]
        mode = "cool" if (tin > target + 0.5 or (tout_end > target and tin >= target - 0.5)) else "heat"
    lr = (learn or {}).get(rule["entity"], {}).get(mode) or {}
    rate = float(lr.get("rate") or PRECOND_DEFAULT_RATE[mode])
    pkw = float(rule.get("power_kw") or 0.9)
    ok_T = (lambda T: T <= target + 0.3) if mode == "cool" else (lambda T: T >= target - 0.3)
    best = None
    early = max(0, n - int(rule.get("early_min", 120) / 60 / SLOT_H))
    for s in range(max(now_i, early), n):
        for deep in range(0, int(rule.get("adjust", 1)) + 1):
            for sw in ([s] if deep == 0 else range(s + 1, n)):
                T, kwh, yen = precond_simulate(tin, target, mode, slots, s, deep, sw, rate, pkw)
                if not ok_T(T):
                    continue
                key = (round(yen, 1), -s, deep)
                if best is None or key < best[0]:
                    best = (key, s, deep, sw, T, kwh, yen)
    # 間に合う組み合わせが無い（室温が遠い）：できるだけ早くつける
    late = best is None
    if late:
        s = max(now_i, early)
        T, kwh, yen = precond_simulate(tin, target, mode, slots, s, 0, s, rate, pkw)
        best = (None, s, 0, s, T, kwh, yen)
    _, s, deep, sw, T, kwh, yen = best
    # 比べる相手：目標の1時間前に、目標の温度でつけた場合
    b = max(0, n - int(1 / SLOT_H))
    bT, bk, by = precond_simulate(tin, target, mode, slots, b, 0, b, rate, pkw)
    sign = -1 if mode == "cool" else 1
    steps = [{"at": slots[s]["t"].strftime("%Y-%m-%dT%H:%M"), "temp": target + sign * deep}]
    if deep:
        steps.append({"at": slots[sw]["t"].strftime("%Y-%m-%dT%H:%M"), "temp": target})
    return {"mode": mode, "steps": steps, "start": steps[0]["at"], "end_temp": round(T, 1), "kwh": round(kwh, 2), "yen": round(yen, 1),
            "baseline_yen": round(by, 1) if ok_T(bT) else None, "late": late, "rate": round(rate, 2), "tin": round(tin, 1),
            "tout": round(slots[-1]["tout"], 1)}


def _precond_room_temp(rule, ac):
    if rule.get("source"):
        sv = ha_state(rule["source"])
        if sv and sv.get("state") not in ("unknown", "unavailable", None):
            return float(sv["state"])
    t = (ac.get("attributes") or {}).get("current_temperature") if ac else None
    return float(t) if t is not None else None


def _precond_target_dt(rule, now):
    hh, mm = map(int, rule["time"].split(":"))
    t = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    return t


def precond_preview(rule, now=None):
    """いまの状態で試算する（画面の「試算」用。機器は動かさない）"""
    now = now or datetime.now()
    rule = (clean_precond([rule]) or [None])[0]
    if not rule:
        raise ValueError("設定が正しくありません")
    tdt = _precond_target_dt(rule, now)
    if tdt <= now:
        tdt += timedelta(days=1)
    ac = ha_state(rule["entity"])
    tin = _precond_room_temp(rule, ac)
    if tin is None:
        raise RuntimeError("室温が読めません")
    first = tdt - timedelta(minutes=rule["early_min"])
    start = max(first, now.replace(second=0, microsecond=0))
    start = start - timedelta(minutes=start.minute % 15) if start > first else first
    slots = precond_inputs(start, tdt)
    plan = precond_plan(rule, tin, slots, 0, precond_learn)
    plan["target_at"] = tdt.strftime("%Y-%m-%dT%H:%M")
    return plan


def _precond_notify(rule, msg):
    if not rule.get("notify"):
        return
    try:
        ss_notify_send("エアコン（目標の時刻に快適に）", msg)
    except Exception as e:
        print("お知らせでエラー:", e, flush=True)


def precond_tick(now=None, run=None):
    """1分ごと：計画を立て（目標の時刻の数時間前から15分ごとに見直し）、時刻が来たら設定を送る"""
    now = now or datetime.now()
    run = run or run_device_timer
    for rule in conf.get("precond_rules") or []:
        rid = rule.get("id")
        st = precond_state.setdefault(rid, {"log": []})
        if not rule.get("enabled"):
            st["status"] = "オフ"
            continue
        tdt = _precond_target_dt(rule, now)
        day = tdt.date().isoformat()
        if st.get("day") != day:
            st.update(day=day, plan=None, done=[], stopped=None, started=False, last=None, planned_at=0, start_temp=None, reached=None)
        if now.weekday() not in rule.get("days", list(range(7))):
            st["status"] = "今日はお休みの日です"
            continue
        if rule.get("holiday_skip") and is_jp_holiday(now.date()):
            st["status"] = "今日は祝日なので、お休みです"
            continue
        if now >= tdt + timedelta(minutes=1):
            if st.get("started") and not st.get("learned"):
                st["learned"] = True
                _precond_learn(rule, st)
            st["status"] = st.get("stopped") or ("目標の時刻を過ぎました" + ("（動かしました）" if st.get("started") else ""))
            continue
        first = tdt - timedelta(minutes=int(rule.get("early_min", 120)) + 30)
        if now < first:
            st["status"] = f"{first.strftime('%H:%M')} ごろから計画を立てます"
            continue
        if st.get("stopped"):
            st["status"] = st["stopped"]
            continue
        try:
            ac = ha_state(rule["entity"])
        except Exception as e:
            st["status"] = f"Home Assistant から読めませんでした：{e}"
            continue
        a = ac.get("attributes") or {}
        mode_now, sp_now = ac.get("state"), a.get("temperature")
        try:
            tin = _precond_room_temp(rule, ac)
        except Exception:
            tin = None
        if tin is None:
            st["status"] = "室温が読めません"
            continue
        # 人が操作したら、その日はもう触らない
        last = st.get("last")
        if st.get("started") and last and time.time() - last["at"] > 90 and (mode_now != last["mode"] or (sp_now is not None and float(sp_now) != float(last["temp"]))):
            st["stopped"] = "手で操作されたので、今日はここまでにしました"
            st["log"] = ([[time.time(), st["stopped"]]] + st["log"])[:30]
            log(f"目標の時刻に快適に：{a.get('friendly_name', rule['entity'])} は手で操作されたので、今日はここまでにしました")
            continue
        if not st.get("started") and mode_now not in (None, "off", "unavailable", "unknown"):
            st["status"] = "すでに動いているので、そのままにしています"
            continue
        if st.get("started") and st.get("reached") is None and st.get("plan"):
            sp = st["plan"]["steps"][0]["temp"]
            if (st["plan"]["mode"] == "cool" and tin <= sp + 0.3) or (st["plan"]["mode"] == "heat" and tin >= sp - 0.3):
                st["reached"] = time.time()
        # 計画を立てる（まだ始めていなければ15分ごとに見直す）
        if not st.get("started") and time.time() - st.get("planned_at", 0) >= 900:
            try:
                start = now.replace(second=0, microsecond=0)
                start -= timedelta(minutes=start.minute % 15)
                slots = precond_inputs(start, tdt)
                r2 = dict(rule, early_min=max(15, int((tdt - start).total_seconds() // 60)) if start > tdt - timedelta(minutes=rule["early_min"]) else rule["early_min"])
                plan = precond_plan(r2, tin, slots, 0, precond_learn)
                plan["target_at"] = tdt.strftime("%Y-%m-%dT%H:%M")
                st["plan"], st["planned_at"] = plan, time.time()
            except Exception as e:
                st["status"] = f"試算できませんでした：{e}"
                continue
        plan = st.get("plan")
        if not plan:
            continue
        for i, step in enumerate(plan["steps"]):
            if i in st["done"] or now < datetime.strptime(step["at"], "%Y-%m-%dT%H:%M"):
                continue
            try:
                run({"entity": rule["entity"], "action": "set_hvac_mode", "data": {"hvac_mode": plan["mode"], "temperature": step["temp"]}})
            except Exception as e:
                st["status"] = f"エアコンを操作できませんでした：{e}"
                break
            st["done"].append(i)
            st["last"] = {"at": time.time(), "mode": plan["mode"], "temp": step["temp"]}
            what = f"{HVAC_NAME.get(plan['mode'], plan['mode'])} {step['temp']:g}℃"
            if i == 0:
                st["started"], st["start_temp"] = True, tin
                msg = f"{what}でつけました（室温 {tin:.1f}℃・{rule['time']} に {rule['temp']:g}℃ の予定・見込み {plan['yen']:.0f}円）"
            else:
                msg = f"{what}にしました（目標の温度へ）"
            st["log"] = ([[time.time(), msg]] + st["log"])[:30]
            log(f"目標の時刻に快適に：{a.get('friendly_name', rule['entity'])} を{msg}")
            _precond_notify(rule, f"{a.get('friendly_name', rule['entity'])}：{msg}")
        if st.get("started"):
            st["status"] = f"動かしています（室温 {tin:.1f}℃・{rule['time']} に {rule['temp']:g}℃）"
        else:
            st["status"] = f"{plan['start'][11:]} に {HVAC_NAME.get(plan['mode'], plan['mode'])} {plan['steps'][0]['temp']:g}℃ でつける予定（見込み {plan['yen']:.0f}円）"


def _precond_learn(rule, st):
    """つけてから設定温度に届くまでの速さを学習する（1時間に何℃）"""
    plan = st.get("plan") or {}
    t0, reached = st.get("start_temp"), st.get("reached")
    if t0 is None or not reached or not plan.get("steps"):
        return
    began = st["log"][-1][0] if st.get("log") else None
    started_at = min((x[0] for x in st["log"] if "つけました" in x[1]), default=began)
    if not started_at or reached <= started_at:
        return
    hours = (reached - started_at) / 3600
    moved = abs(t0 - plan["steps"][0]["temp"])
    if hours < 0.1 or moved < 1.0:
        return
    obs = max(0.5, min(8.0, moved / hours))
    m = plan["mode"]
    with lock:
        cur = precond_learn.setdefault(rule["entity"], {}).setdefault(m, {"rate": PRECOND_DEFAULT_RATE[m], "n": 0})
        cur["rate"] = round(cur["rate"] * 0.7 + obs * 0.3, 2) if cur["n"] else round(obs, 2)
        cur["n"] += 1
        save_json(PRECOND_LEARN_PATH, precond_learn)


def precond_loop():
    while True:
        try:
            precond_tick()
        except Exception as e:
            print("目標の時刻に快適に でエラー:", e, flush=True)
        time.sleep(60)


def precond_public():
    return {"rules": conf.get("precond_rules") or [], "learn": precond_learn,
            "state": {k: {kk: vv for kk, vv in v.items() if kk in ("status", "plan", "log", "started", "stopped")} for k, v in precond_state.items()}}


def run_alert_loop():
    while True:
        try:
            run_alert_tick()
        except Exception as e:
            print("つけっぱなしのお知らせでエラー:", e, flush=True)
        time.sleep(60)


def el_rescue_loop():
    while True:
        try:
            el_rescue_tick()
        except Exception as e:
            print("名乗りの依頼でエラー:", e, flush=True)
        time.sleep(30)


def el_call(eid, service, data=None):
    """ECHONET Lite の機器を操作する（アプリの操作と同じ対応）。失敗したら例外"""
    data = data or {}
    domain, ip, eoj = el_target(eid)
    on, off = (0x80, b"\x30"), (0x80, b"\x31")
    props = []
    if service in ("turn_on", "turn_off"):
        props = [on if service == "turn_on" else off]
        if domain == "light" and service == "turn_on" and data.get("brightness_pct") is not None:
            props.append((0xB0, bytes([max(0, min(100, int(data["brightness_pct"])))])))
    elif service == "toggle":
        v = el.get(ip, eoj, [0x80], timeout=4) or {}
        props = [off if v.get(0x80) == b"\x30" else on]
    elif domain == "climate" and service in ("set_hvac_mode", "set_temperature"):
        mode = data.get("hvac_mode")
        if mode == "off":
            props = [off]
        else:
            if mode:
                if mode not in EL_MODE:
                    raise ValueError(f"この運転モード（{mode}）には対応していません")
                props += [on, (0xB0, bytes([EL_MODE[mode]]))]
            if data.get("temperature") is not None and mode not in ("fan_only", "dry"):
                props.append((0xB3, bytes([max(0, min(50, int(round(float(data["temperature"])))))])))
            if data.get("fan_mode") is not None and str(data["fan_mode"]) in EL_FAN:
                props.append((0xA0, bytes([EL_FAN[str(data["fan_mode"])]])))
    elif domain == "climate" and service == "set_fan_mode":
        f = str(data.get("fan_mode"))
        if f not in EL_FAN:
            raise ValueError(f"この風量（{f}）には対応していません")
        props = [(0xA0, bytes([EL_FAN[f]]))]
    elif domain == "cover" and service in ("open_cover", "close_cover", "stop_cover"):
        props = [(0xE0, bytes([{"open_cover": 0x41, "close_cover": 0x42, "stop_cover": 0x43}[service]]))]
    elif domain == "cover" and service == "set_cover_position":
        props = [(0xE1, bytes([max(0, min(100, int(data.get("position") or 0)))]))]
    if not props:
        raise ValueError(f"この操作（{service}）には対応していません")
    for epc, edt in props:
        err = el.setc(ip, eoj, epc, edt)
        if err:
            raise RuntimeError(err)


def _ws_send(sock, obj):
    data = json.dumps(obj).encode()
    hdr = bytearray([0x81])
    n = len(data)
    if n < 126:
        hdr.append(0x80 | n)
    elif n < 65536:
        hdr.append(0x80 | 126); hdr += struct.pack(">H", n)
    else:
        hdr.append(0x80 | 127); hdr += struct.pack(">Q", n)
    mask = os.urandom(4)
    hdr += mask
    sock.sendall(bytes(hdr) + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

def _ws_recv_exact(sock, n):
    b = b""
    while len(b) < n:
        c = sock.recv(n - len(b))
        if not c:
            raise ConnectionError("切れました")
        b += c
    return b

def _ws_recv(sock):
    buf = b""
    while True:
        h = _ws_recv_exact(sock, 2)
        fin, op, n = h[0] & 0x80, h[0] & 0x0F, h[1] & 0x7F
        if n == 126:
            n = struct.unpack(">H", _ws_recv_exact(sock, 2))[0]
        elif n == 127:
            n = struct.unpack(">Q", _ws_recv_exact(sock, 8))[0]
        mask = _ws_recv_exact(sock, 4) if h[1] & 0x80 else None
        payload = _ws_recv_exact(sock, n)
        if mask:
            payload = bytes(x ^ mask[i % 4] for i, x in enumerate(payload))
        if op == 0x8:
            raise ConnectionError("Home Assistant が接続を閉じました")
        if op == 0x9:  # ping → pong
            sock.sendall(bytes([0x8A, 0x80 | len(payload)]) + b"\0\0\0\0" + payload)
            continue
        if op in (0x1, 0x0, 0x2):
            buf += payload
            if fin:
                return json.loads(buf.decode("utf-8", "replace"))



def _ws_connect(token=None):
    """Home Assistant の WebSocket につないで認証まで済ませる（家の中の http だけ）。認証済みのソケットを返す。
    token を渡すとそのトークン（アプリの人のもの）で、なければサーバーに登録した鍵で"""
    import base64
    import urllib.parse as up
    base, tok = ha_base_url(), token or conf.get("ha_token") or ""
    if not base or not tok:
        raise RuntimeError("Home Assistant の鍵が登録されていません")
    u = up.urlparse(base)
    port = u.port or (443 if u.scheme == "https" else 80)
    if u.scheme == "https":
        raise RuntimeError("家の中の http の Home Assistant だけ対応しています")
    sock = socket.create_connection((u.hostname, port), timeout=30)
    key = base64.b64encode(os.urandom(16)).decode()
    sock.sendall((f"GET /api/websocket HTTP/1.1\r\nHost: {u.hostname}:{port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                  f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
    head = b""
    while b"\r\n\r\n" not in head:
        c = sock.recv(1)
        if not c:
            raise ConnectionError("返事がありません")
        head += c
    if b" 101 " not in head.split(b"\r\n")[0]:
        raise ConnectionError(head.split(b"\r\n")[0].decode(errors="replace"))
    _ws_recv(sock)  # auth_required
    _ws_send(sock, {"type": "auth", "access_token": tok})
    r = _ws_recv(sock)
    if r.get("type") != "auth_ok":
        sock.close()
        raise ConnectionError("Home Assistant の鍵が使えません")
    return sock


def ha_ws_request(msgs, timeout=60, token=None):
    """Home Assistant の WebSocket に問い合わせを送り、それぞれの result を順に返す（読むだけの問い合わせ用）"""
    sock = _ws_connect(token)
    try:
        sock.settimeout(timeout)
        out = {}
        for i, m in enumerate(msgs, 1):
            _ws_send(sock, dict(m, id=i))
        while len(out) < len(msgs):
            r = _ws_recv(sock)
            if r.get("type") == "result" and r.get("id") in range(1, len(msgs) + 1):
                if not r.get("success"):
                    raise RuntimeError(((r.get("error") or {}).get("message")) or "Home Assistant がエラーを返しました")
                out[r["id"]] = r.get("result")
        return [out[i] for i in range(1, len(msgs) + 1)]
    finally:
        try:
            sock.close()
        except Exception:
            pass


def ha_ws_loop():
    """Home Assistant の WebSocket につなぎ、イベント homepanel_el（スケジュール・オートメーションからの ECHONET Lite の操作）を受け取る"""
    import base64
    import socket
    import struct
    import urllib.parse as up

    send, recv = _ws_send, _ws_recv

    while True:
        base, tok = ha_base_url(), conf.get("ha_token") or ""
        if not base or not tok:
            time.sleep(60)
            continue
        try:
            u = up.urlparse(base)
            port = u.port or (443 if u.scheme == "https" else 80)
            if u.scheme == "https":
                time.sleep(300)  # 家の中の http だけ対応
                continue
            sock = socket.create_connection((u.hostname, port), timeout=30)
            key = base64.b64encode(os.urandom(16)).decode()
            sock.sendall((f"GET /api/websocket HTTP/1.1\r\nHost: {u.hostname}:{port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                          f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n").encode())
            head = b""
            while b"\r\n\r\n" not in head:
                # 1バイトずつ読む（続けて届く最初のメッセージを読み捨てないように）
                c = sock.recv(1)
                if not c:
                    raise ConnectionError("返事がありません")
                head += c
            if b" 101 " not in head.split(b"\r\n")[0]:
                raise ConnectionError(head.split(b"\r\n")[0].decode(errors="replace"))
            sock.settimeout(None)
            recv(sock)  # auth_required
            send(sock, {"type": "auth", "access_token": tok})
            r = recv(sock)
            if r.get("type") != "auth_ok":
                raise ConnectionError("Home Assistant の鍵が使えません")
            send(sock, {"id": 1, "type": "subscribe_events", "event_type": "homepanel_el"})
            send(sock, {"id": 2, "type": "subscribe_events", "event_type": REMOTE_EVENT})  # 外出先からの操作
            remote_state["pushed_at"] = 0  # Home Assistant を再起動すると消えるので、つながったらすぐ送り直す
            state["ha_ws"] = "つながっています"
            sock.settimeout(50)
            last_ping = time.time()
            while True:
                try:
                    m = recv(sock)
                except socket.timeout:
                    m = None
                if time.time() - last_ping > 45:
                    last_ping = time.time()
                    send(sock, {"id": int(time.time()), "type": "ping"})
                if not m or m.get("type") != "event":
                    continue
                d = (m.get("event") or {}).get("data") or {}
                if m.get("id") == 2:
                    uid = ((m.get("event") or {}).get("context") or {}).get("user_id")
                    threading.Thread(target=remote_handle, args=(d, uid), daemon=True).start()
                    continue
                eid, svc = d.get("entity_id"), d.get("service")
                name = d.get("name") or eid

                def run(eid=eid, svc=svc, d=d, name=name):
                    try:
                        el_call(eid, svc, d.get("data") or {})
                        log(f"自動化：{name} を操作しました（ECHONET Lite・{svc}）")
                    except Exception as e:
                        log(f"自動化：{name} を操作できませんでした（ECHONET Lite：{e}）")
                threading.Thread(target=run, daemon=True).start()
        except Exception as e:
            state["ha_ws"] = f"つながっていません（{e}）"
            print("Home Assistant の WebSocket:", e, flush=True)
            time.sleep(30)


# ================= 外出先からの操作（Home Assistant 経由の中継） =================
# 外出先のアプリは、家のサーバーにも機器にも直接つながらない。そこで、Home Assistant のスクリプト（REMOTE_SCRIPT）を呼び、
# スクリプトが出すイベントをこのサーバーが受けて機器を動かす（スクリプトなら、管理者でない家族も呼べる）。
# 機器の状態と操作の結果は、センサー（REMOTE_SENSOR）の属性に載せて返す。
# 受け付けるのは、設定で選んだ機器の、決まった操作だけ。お湯はりは、栓を確かめられないので受け付けない。
REMOTE_EVENT = "homepanel_remote"
REMOTE_SCRIPT = "homepanel_remote"
REMOTE_SENSOR = "sensor.homepanel_remote"
REMOTE_SERVICES = {
    "climate": ("turn_on", "turn_off", "set_hvac_mode", "set_temperature", "set_fan_mode"),
    "light": ("turn_on", "turn_off", "toggle"), "switch": ("turn_on", "turn_off", "toggle"),
    "cover": ("open_cover", "close_cover", "stop_cover", "set_cover_position"),
    "eco": ("boost", "auto"),
}
REMOTE_PROPS = {"climate": [0x80, 0xB0, 0xB3, 0xBB, 0xBA, 0xA0], "light": [0x80, 0xB0], "switch": [0x80], "cover": [0x80, 0xE0, 0xEA, 0xE1]}
REMOTE_WORD = {"turn_on": "つける", "turn_off": "消す", "toggle": "切り替え", "set_hvac_mode": "運転モード", "set_temperature": "温度", "set_fan_mode": "風量",
               "open_cover": "開ける", "close_cover": "閉める", "stop_cover": "止める", "set_cover_position": "開き具合", "boost": "沸き増し", "auto": "止めて自動に戻す"}
REMOTE_POLL_S = 120     # 機器の状態を読む間隔（読みすぎるとエアコンの返事が遅れるので、短くしすぎない）
remote_state = {"props": {}, "results": [], "seen": [], "calls": [], "polled_at": 0, "pushed_at": 0, "pushed": None,
                "script_ok": False, "script_at": 0, "error": None, "cleared": False, "users": {}, "users_at": 0}
remote_wake = threading.Event()


def clean_remote_devices(v):
    if not isinstance(v, list) or len(v) > 40:
        return None
    out = []
    for x in v:
        eid = x.get("id") if isinstance(x, dict) else None
        if not is_el_entity(eid) or eid.split(".")[0] not in REMOTE_PROPS:
            return None
        if eid not in [o["id"] for o in out]:
            out.append({"id": eid, "name": str(x.get("name") or eid)[:40]})
    return out


def remote_check(target, service, data):
    """外出先からの操作を確かめる。よければ整えた data、だめなら ValueError"""
    dom = "eco" if target == "eco" else str(target or "").split(".")[0]
    if dom == "eco":
        if not conf.get("remote_eco"):
            raise ValueError("エコキュートは、外出先からの操作がオフです")
    elif target not in [d.get("id") for d in conf.get("remote_devices") or []]:
        raise ValueError("この機器は、外出先からの操作がオフです")
    if service not in REMOTE_SERVICES.get(dom, ()):
        raise ValueError("この操作は、外出先からはできません")
    if isinstance(data, str):
        try:
            data = json.loads(data) if data.strip() else {}
        except ValueError:
            raise ValueError("操作の内容が正しくありません")
    if not isinstance(data, dict):
        data = {}
    out = {}
    try:
        for k, lo, hi in (("temperature", 16, 32), ("brightness_pct", 0, 100), ("position", 0, 100)):
            if data.get(k) is not None:
                v = float(data[k])
                if not lo <= v <= hi:
                    raise ValueError(f"値は {lo}〜{hi} の範囲で指定してください")
                out[k] = v
    except TypeError:
        raise ValueError("操作の内容が正しくありません")
    for k, ok in (("hvac_mode", set(EL_MODE) | {"off"}), ("fan_mode", set(EL_FAN))):
        if data.get(k) is not None:
            if str(data[k]) not in ok:
                raise ValueError("この設定には対応していません")
            out[k] = str(data[k])
    need = {"set_temperature": "temperature", "set_hvac_mode": "hvac_mode", "set_fan_mode": "fan_mode", "set_cover_position": "position"}.get(service)
    if need and need not in out:
        raise ValueError("操作の内容が足りません")
    return out


def remote_user_name(uid):
    if not uid:
        return "不明"
    if time.time() - remote_state["users_at"] > 3600 or uid not in remote_state["users"]:
        remote_state["users_at"] = time.time()
        try:
            remote_state["users"] = {u.get("id"): u.get("name") for u in ha_ws_request([{"type": "config/auth/list"}], timeout=8)[0] or []}
        except Exception as e:
            print("ユーザーの名前を読めませんでした:", e, flush=True)
    return remote_state["users"].get(uid) or "不明"


def heat_control(action):
    """今すぐ沸き増し（start）・止めて自動に戻す（auto）。うまくいかなければ理由"""
    # アプリでの操作は、あとから押したほうとして、リモコンなどの設定の優先を終わりにする
    if action in ("start", "auto") and state.get("override"):
        override_end("アプリで操作したため", restore=False)
    if action == "start":
        s = eco_caps["set"]
        if s is None or 0xC0 in s:
            eco_set(0xC0, b"\x41")
        err = eco_set(0xB0, b"\x42")
        log("手動で沸き増しを始めました" if not err else f"手動の沸き増しができませんでした（{err}）")
        if err:
            return f"エコキュートが沸き増しを受け付けませんでした（{err}）"
        with lock:
            state["ext"]["B0"]["app"] = True   # アプリで始めた沸き増しが終わっても、外からの操作とはみなさない
        state["min_heat"] = None
    elif action == "auto":
        if (state.get("min_heat") or {}).get("on"):
            # 手で止めたら、すぐにまた沸かし始めないように3時間休む
            state["min_heat"] = {"on": False, "snooze": time.time() + 3 * 3600}
            log("お湯の下限のための沸き増しを手で止めました（3時間は沸かし始めません）")
        eco_auto("手動の操作")
    return None


def remote_handle(d, uid=None, now=None, sleep=time.sleep):
    """外出先からの操作を1つ実行し、結果を残す。戻り値：結果の dict（受け付けなければ None）"""
    now = now or time.time()
    req = re.sub(r"[^A-Za-z0-9]", "", str(d.get("req") or ""))[:24]
    if not conf.get("remote_enabled") or not req:
        return None
    with lock:
        if req in remote_state["seen"]:
            return None  # 同じ合図が2回届いても、1回だけ動かす
        remote_state["seen"] = (remote_state["seen"] + [req])[-50:]
        remote_state["calls"] = [t for t in remote_state["calls"] if now - t < 60] + [now]
        busy = len(remote_state["calls"]) > 30
    target, service = str(d.get("target") or ""), str(d.get("service") or "")
    name = "エコキュート" if target == "eco" else next((x["name"] for x in conf.get("remote_devices") or [] if x.get("id") == target), target[:60])
    who = remote_user_name(uid)
    err = None
    try:
        if busy:
            raise ValueError("操作が続いているため、1分ほど待ってからもう一度試してください")
        data = remote_check(target, service, d.get("data"))
        if target == "eco":
            if not conf.get("eco_ip"):
                raise ValueError("エコキュートが登録されていません")
            if service == "boost" and state.get("away") == "stop":
                raise ValueError("留守の設定で沸き上げを止めています")
            e = heat_control("start" if service == "boost" else "auto")
            if e:
                raise RuntimeError(e)
        else:
            el_call(target, service, data)
    except Exception as e:
        err = str(e)[:120] or "操作できませんでした"
    word = REMOTE_WORD.get(service, service[:20])
    log(f"外出先からの操作（{who}）：{name}・{word}" + (f"：できませんでした（{err}）" if err else ""))
    if not err:
        # 実際に変わったかを、機器から読み直して返す
        sleep(1.5)
        try:
            eco_read() if target == "eco" else remote_read(target)
        except Exception as e:
            print("操作のあとの読み直しでエラー:", e, flush=True)
    r = {"req": req, "ok": not err, "msg": err or "", "at": int(now), "who": who, "name": name, "what": word}
    with lock:
        remote_state["results"] = (remote_state["results"] + [r])[-10:]
    try:
        remote_push(force=True)
    except Exception as e:
        remote_state["error"] = f"Home Assistant に送れませんでした：{e}"
    return r


def remote_read(eid):
    dom, ip, eoj = el_target(eid)
    v = el.get(ip, eoj, REMOTE_PROPS[dom], timeout=4)
    with lock:
        cur = remote_state["props"].get(eid) or {"p": {}}
        if v:
            cur = {"online": True, "p": {**cur["p"], **{f"{k:02X}": b.hex() for k, b in v.items()}}}
        else:
            cur = {"online": False, "p": cur["p"]}
        remote_state["props"][eid] = cur
    return cur


def remote_attributes():
    eco = state.get("eco") or {}
    devs = {}
    for d in conf.get("remote_devices") or []:
        p = remote_state["props"].get(d["id"]) or {"online": False, "p": {}}
        devs[d["id"]] = {"name": d["name"], "online": bool(p.get("online")), "p": p["p"]}
    return {"friendly_name": "ホームパネル：外出先からの操作", "icon": "mdi:home-export-outline", "v": 1, "devices": devs,
            "eco": {k: eco.get(k) for k in ("online", "remain", "tank", "heating", "manual", "can_manual")} if conf.get("remote_eco") else None,
            "results": [{k: r[k] for k in ("req", "ok", "msg")} for r in remote_state["results"]]}


def remote_push(force=False, post=None, now=None):
    """状態と結果を Home Assistant のセンサーに載せる（変わったとき・10分ごと）"""
    now = now or time.time()
    post = post or (lambda eid, body: ha_req("POST", f"/api/states/{eid}", body))
    a = remote_attributes()
    sig = json.dumps(a, sort_keys=True, ensure_ascii=False)
    if not force and sig == remote_state["pushed"] and now - remote_state["pushed_at"] < 600:
        return False
    post(REMOTE_SENSOR, {"state": "on", "attributes": dict(a, at=int(now))})
    remote_state.update(pushed=sig, pushed_at=now, error=None)
    return True


def remote_script_config():
    return {"alias": "ホームパネル：外出先からの操作", "description": "ホームパネルのアプリが、外出先から機器を動かすときに使います（自動で作成。消さないでください）",
            "icon": "mdi:home-export-outline", "mode": "parallel", "max": 20,
            "sequence": [{"event": REMOTE_EVENT, "event_data": {
                "req": "{{ hp_req | default('') }}", "target": "{{ hp_target | default('') }}",
                "service": "{{ hp_service | default('') }}", "data": "{{ hp_data | default('') }}"}}]}


def remote_script(on):
    """中継用のスクリプトを Home Assistant に用意する／消す"""
    path = f"/api/config/script/config/{REMOTE_SCRIPT}"
    try:
        cur = ha_req("GET", path)
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise
        cur = None
    if not on:
        if cur is not None:
            ha_req("DELETE", path)
        return
    want = remote_script_config()
    if not cur or any(cur.get(k) != v for k, v in want.items()):
        ha_req("POST", path, want)


def remote_tick(now=None):
    now = now or time.time()
    if not conf.get("ha_token"):
        remote_state["error"] = "サーバーに Home Assistant の鍵が登録されていません" if conf.get("remote_enabled") else None
        return
    if not conf.get("remote_enabled"):
        if not remote_state["cleared"]:
            # オフにしたら、スクリプトも、載せた状態も消す
            remote_script(False)
            try:
                ha_req("DELETE", f"/api/states/{REMOTE_SENSOR}")
            except urllib.error.HTTPError as e:
                if e.code != 404:
                    raise
            remote_state.update(cleared=True, script_ok=False, script_at=0, pushed=None, pushed_at=0, props={}, results=[], error=None)
        return
    remote_state["cleared"] = False
    if not remote_state["script_ok"] or now - remote_state["script_at"] > 3600:
        remote_state["script_ok"] = False
        remote_script(True)
        remote_state.update(script_ok=True, script_at=now)
    if now - remote_state["polled_at"] >= REMOTE_POLL_S:
        remote_state["polled_at"] = now
        ids = [d["id"] for d in conf.get("remote_devices") or []]
        with lock:
            remote_state["props"] = {k: v for k, v in remote_state["props"].items() if k in ids}
        for eid in ids:
            remote_read(eid)
    remote_push(now=now)


def remote_loop():
    while True:
        try:
            remote_tick()
        except Exception as e:
            remote_state["error"] = f"外出先からの操作の準備ができませんでした：{e}"
            print(remote_state["error"], flush=True)
        remote_wake.wait(20)
        remote_wake.clear()


def remote_public():
    return {"ready": bool(conf.get("remote_enabled") and remote_state["script_ok"] and remote_state["pushed_at"]), "error": remote_state["error"],
            "last": [{k: r[k] for k in ("at", "who", "name", "what", "ok", "msg")} for r in remote_state["results"][::-1]]}


def device_timer_loop():
    while True:
        try:
            now = time.time()
            due = [t for t in list(device_timers) if t.get("at", 0) <= now]
            for t in due:
                try:
                    run_device_timer(t)
                    log(f"タイマー：{t.get('name') or t['entity']} を{timer_label(t)}（{t.get('by') or '画面'}で設定）")
                except Exception as e:
                    log(f"タイマー：{t.get('name') or t['entity']} を{timer_label(t)}ことができませんでした（{e}）")
                with lock:
                    if t in device_timers:
                        device_timers.remove(t)
                    save_json(TIMERS_PATH, device_timers)
        except Exception as e:
            print("タイマーでエラー:", e, flush=True)
        time.sleep(10)


def timers_public():
    with lock:
        out = [dict(t, label=timer_label(t)) for t in sorted(device_timers, key=lambda x: x.get("at", 0))]
    return {"timers": out, "ha_token_set": bool(conf.get("ha_token")), "now": time.time()}


def climate_loop():
    while True:
        try:
            climate_tick()
        except Exception as e:
            print("温度調整でエラー:", e, flush=True)
        time.sleep(60)


def climate_public():
    out = {}
    for eid, cs in climate_state.items():
        out[eid] = {k: cs.get(k) for k in ("status", "name", "mode", "target", "temp", "source_name", "at", "actions", "temps")}
    return {"enabled": bool(conf.get("climate_enabled")), "rules": conf.get("climate_rules") or [], "state": out,
            "ha_token_set": bool(conf.get("ha_token"))}


def read_surplus():
    """余剰（W）。AiSEG2 が設定されていればそれを、なければスマートメーター（ECHONET Lite）を使う"""
    if conf.get("aiseg_url"):
        v = aiseg_surplus_w()
        if v is not None:
            return v, "AiSEG2"
    if conf.get("meter_ip"):
        v = meter_surplus_w()
        if v is not None:
            return v, "スマートメーター"
    return None, None


def set_each(props):
    out = {}
    s = eco_caps["set"]
    for epc, edt in props:
        if epc not in SAFE_SET:
            continue
        if s is not None and epc not in s:
            out[epc] = "この機種は設定に対応していません"
            continue
        out[epc] = eco_set(epc, edt)
    return out


retry_at = [0.0]
morning_checked = [""]


def plan_target():
    now = datetime.now()
    return now.date() if now.hour < 5 else now.date() + timedelta(days=1)


def run_plan(manual=False):
    target = plan_target()

    def result(ok, msg, sunny=None):
        with lock:
            state["plan"] = {"date": target.isoformat(), "ok": ok, "message": msg, "at": time.time(), "sunny": sunny}
        retry_at[0] = 0 if ok else time.time() + 600
        log(("" if msg.startswith("⚠") else "✓ " if ok else "✕ ") + msg)
        return ok

    if not conf["shift"]:
        return result(True, "夜の沸き上げを昼にずらす設定はオフです（いつもどおり夜に沸かします）")
    if not conf["eco_ip"]:
        return result(False, "エコキュートの IP アドレスが設定されていません")
    eco = eco_read()
    if not eco or not eco.get("online"):
        return result(False, f"エコキュート（{conf['eco_ip']}）から返事がありません" + ("" if manual else "（10分後にもう一度試します）"))
    if manual:
        state["shift_unsupported"] = False
    name = "今日" if target == date.today() else "明日"
    info = None
    try:
        sunny, info = forecast_solar(target)
        note = info["note"]
        state["forecast"] = dict(info, date=target.isoformat(), at=time.time())
    except Exception as e:
        print("日射量の予報を使えませんでした:", e, flush=True)
        try:
            sunny, code = forecast_sunny(target)
            note = "（日射量の予報が使えないため、天気の種類で判断）"
        except Exception as e2:
            return result(False, f"{name}の天気予報を読めませんでした：{e2}")
    # くもりの日でも、昼に沸かせる見込みの分だけ夜を減らす（オプション・「夜は止める」方式のとき）
    state["solar_partial"] = None
    if not sunny and conf.get("ss_partial") and conf.get("night_method") == "stop" and isinstance(info, dict) and info.get("need"):
        frac = float(info.get("surplus") or 0) / float(info["need"])
        if frac >= 0.3:
            state["solar_partial"] = {"date": target.isoformat(), "frac": round(min(frac, 0.95), 2)}
            sunny = True
            note += f"（くもりでも昼に約{round(min(frac, 0.95) * 100)}%ぶん沸かせる見込みなので、夜はその分だけ減らします）"
    base_result = result

    def result(ok, msg, sunny_=None):
        return base_result(ok, msg + (note if ok else ""), sunny_)
    if conf.get("night_method") == "stop":
        return stop_plan(sunny, name, eco, result)
    if state.get("shift_unsupported") or (eco_caps["set"] is not None and 0xC7 not in eco_caps["set"]):
        return tank_plan(sunny, name, eco, result)
    if sunny:
        props = [(0xC7, b"\x41"), (0xC9, b"\x01"), (0xCA, bytes([max(9, min(17, int(conf["start_hour"])))]))]
    else:
        props = [(0xC7, b"\x42"), (0xCA, b"\x00")]
    res = set_each(props)
    if res.get(0xC7) and "受け付けませんでした" in res[0xC7]:
        # 時刻・回数を先に設定してから、もう一度参加を送る（順番で受け付ける機種があるため）
        res.update(set_each([pp for pp in props if pp[0] != 0xC7][::-1]))
        res.update(set_each([pp for pp in props if pp[0] == 0xC7]))
        if res.get(0xC7) and "受け付けませんでした" in res[0xC7]:
            state["shift_unsupported"] = True
            save_json(STATE_PATH, {k: state.get(k) for k in SAVE_KEYS})
            log("エネルギーシフトを受け付けない機種のため、タンクの運転モードで夜の沸き上げを調整します（エコキュートの応答：" + res[0xC7] + "）")
            return tank_plan(sunny, name, eco, result)
    if res.get(0xC7):
        return result(False, f"設定できませんでした（{EPC_NAME[0xC7]}：{res[0xC7]}）" + ("" if manual else "（10分後にもう一度試します）"), sunny)
    sub = {k: v for k, v in res.items() if k != 0xC7 and v}
    if sub:
        log("補足：" + "、".join(f"{EPC_NAME[k]}は{v}" for k, v in sub.items()) + "（エコキュートの決まった時刻で沸かします）")
    time.sleep(1.5)
    eco = eco_read()
    want = 0x41 if sunny else 0x42
    if eco and eco.get("shift_raw") is not None and eco["shift_raw"] != want:
        return result(False, f"設定したはずの内容が反映されていません（エコキュートの応答：{eco['shift_raw']:02X}）", sunny)
    if sunny:
        return result(True, f"{name}は晴れの予報：夜の沸き上げを減らして、{conf['start_hour']}時から昼に沸かす設定にしました", True)
    return result(True, f"{name}は晴れない予報：いつもどおり夜に沸かす設定にしました", False)


def tank_plan(sunny, name, eco, result):
    """エネルギーシフトが使えない機種：晴れの予報の夜だけタンクの運転モードを「節約」にして夜の沸き上げを減らす。
    昼の時間帯が終わったら「標準」に戻す。残りのお湯が少ないときは減らさない。"""
    unsup = ("⚠ このエコキュートは、夜の沸き上げを昼にずらす設定（エネルギーシフト）も、タンクの運転モードも外から変えられない機種です。"
             "夜はいつもどおり沸かし、昼に余った電気での沸き増しだけ行います（夜の沸き上げを減らしたいときは、エコキュートのアプリ・リモコンの昼間沸き上げやソーラーチャージなどの設定を使ってください）")
    s = eco_caps["set"]
    if s is not None and 0xB6 not in s:
        return result(True, unsup, sunny)
    remain, tank = (eco or {}).get("remain"), (eco or {}).get("tank")
    pct = remain * 100 // tank if remain is not None and tank else None
    if sunny and pct is not None and pct < 40:
        err = eco_set(0xB6, b"\x41")
        return result(True, f"{name}は晴れの予報ですが、残りのお湯が少ない（{pct}%）ため、夜はいつもどおり沸かします（タンクの運転モード：標準）", sunny)
    want = 0x42 if sunny else 0x41
    err = eco_set(0xB6, bytes([want]))
    if err and "受け付けませんでした" in err:
        return result(True, unsup + f"（タンクの運転モード：{err}）", sunny)
    if err:
        return result(False, f"タンクの運転モードを設定できませんでした：{err}（10分後にもう一度試します）", sunny)
    with lock:
        state["tank_by_us"] = sunny
        state["plan_method"] = "tank"
    if sunny:
        return result(True, f"{name}は晴れの予報：タンクの運転モードを「節約」にして夜の沸き上げを減らし、昼に余った電気で沸き増しします（昼の時間帯のあと「標準」に戻します）", True)
    return result(True, f"{name}は晴れない予報：タンクの運転モードを「標準」にして、いつもどおり夜に沸かします", False)


# ---- お湯の使用量（残りのお湯の減り方から、日ごとに積み上げる） ----
hot_last = {"remain": None, "ref": None}
HOT_DEADBAND_L = 10  # 残りのお湯の量の細かい上下（表示のゆれ）は数えない


def hot_water_track(eco, now=None):
    r = (eco or {}).get("remain")
    if r is None:
        return
    now = now or datetime.now()
    prev = hot_last["remain"]
    hot_last["remain"] = r
    if prev is None:
        hot_last["ref"] = r
        return
    d = now.date().isoformat()
    # 冷めて減る分の予想（外気温の予報を読むことがあるので、lock の外で）
    r0h = (energy.get("days", {}).get(d) or {}).get("hot_r0_h")
    loss = 0.0
    if r0h is not None and state.get("hot_from_aiseg"):
        try:
            loss = loss_liters(datetime.combine(now.date(), datetime.min.time()) + timedelta(hours=r0h), now)
        except Exception:
            loss = 0.0
    with lock:
        day = energy.setdefault("days", {}).setdefault(d, {})
        # 増えた・減ったは、前に数えたところ（ref）から10L以上動いたときだけ数える。
        # 1分ごとの値は数Lずつ上下にゆれることがあり、そのまま足すと沸かした量・使った量が大きくなりすぎるため
        ref = hot_last["ref"] if hot_last["ref"] is not None else prev
        if r <= ref - HOT_DEADBAND_L:
            if not state.get("hot_from_aiseg"):
                day["hot_use_l"] = day.get("hot_use_l", 0) + (ref - r)
                hh = day.setdefault("hot_h", [0.0] * 24)
                hh[now.hour] = round(hh[now.hour] + (ref - r), 1)
            hot_last["ref"] = r
        elif r >= ref + HOT_DEADBAND_L:
            day["hot_heat_ramp_l"] = round(day.get("hot_heat_ramp_l", 0) + (r - ref), 1)
            hot_last["ref"] = r
        # その日の最初の残りの量（起点）
        if "hot_r0" not in day:
            day.update(hot_r0=prev, hot_r0_h=now.hour + now.minute / 60, hot_heat_base=day.get("hot_heat_ramp_l", 0),
                       hot_use_base=day.get("hot_use_l", 0))
        ramp = day.get("hot_heat_ramp_l", 0)
        if state.get("hot_from_aiseg"):
            # 使った量が AiSEG2 から分かるときは、収支で上限をかける：
            # 沸かした量 ≦ （いまの残り − 起点の残り）＋ 使った量 ＋ 冷めて減る分（＋ゆとり20L）
            bal = max(0.0, r - day["hot_r0"] + day.get("hot_use_l", 0) - day.get("hot_use_base", 0) + loss)
            day["hot_heat_l"] = round(min(ramp, day.get("hot_heat_base", 0) + bal + 20), 1)
        else:
            day["hot_heat_l"] = round(ramp, 1)
        day["hot_tank_l"] = (eco or {}).get("tank")
        # 1時間ごとの残りのお湯（その時刻の最初の値）と、沸き上げをしたか（冷めて減る量を学ぶため）
        hr = datetime.now().hour
        rh = day.setdefault("remain_h", [None] * 24)
        if rh[hr] is None:
            rh[hr] = r
        hh_ = day.setdefault("heat_h", [False] * 24)
        if (eco or {}).get("heating") or r >= prev + HOT_DEADBAND_L:
            hh_[hr] = True
        # 残りのお湯の変化（5分ごと・2日分）。エコキュートの画面のグラフ用
        hist = energy.setdefault("hot", [])
        now = time.time()
        if not hist or now - hist[-1][0] >= 300 or abs(hist[-1][1] - r) >= 20:
            hist.append([int(now), r])
            cut = now - 2 * 86400
            while hist and hist[0][0] < cut:
                hist.pop(0)


# ---- お湯の量の予想（過去の使用量から） ----
# 1時間ごとの記録が無い日（日の合計だけの日）に使う、ふつうの家の1日の使い方の割合（0〜23時）
HOT_PROFILE = [1, 0.5, 0.3, 0.3, 0.5, 1.5, 4, 6, 4, 2.5, 2, 2, 2.5, 2, 1.5, 1.5, 2.5, 5, 9, 13, 14, 12, 8, 4]


def hot_day_type(d):
    """平日か休日（土日祝）か。休日はお湯の使い方が違うことが多いので分けて予想する"""
    if d.weekday() >= 5 or is_jp_holiday(d):
        return "holiday"
    return "weekday"


def hot_used(rec, h0, h1):
    """その日の h0 時〜h1 時（h1 は含まない）に使ったお湯（L）。1時間ごとの記録が無ければ日の合計から割合で"""
    hh = rec.get("hot_h")
    if hh and len(hh) >= 24 and sum(hh) > 0:
        return sum(hh[h0:h1]), True
    tot = rec.get("hot_use_l")
    if not tot:
        return None, False
    return tot * sum(HOT_PROFILE[h0:h1]) / sum(HOT_PROFILE), False


def _quantile(vals, q):
    v = sorted(vals)
    if not v:
        return None
    k = (len(v) - 1) * q
    i = int(k)
    return v[i] + (v[min(i + 1, len(v) - 1)] - v[i]) * (k - i)


def hot_clean(items):
    """お湯の記録から、当てにならない日を除く。items：[(その時間帯の量, 1日の合計, 1時間ごとの記録か)]
    ・1日の合計が 0L（10L 未満）の日：留守・記録の抜け
    ・1日の合計が、ほかの日の中央値の 4割未満／2.5倍より多い日：極端に少ない・多い日
    ・その時間帯の量が、四分位の範囲から大きく外れる日（1.5×四分位範囲の外）
    戻り値：(残った items, 除いた日数)"""
    ok = [x for x in items if (x[1] or 0) >= 10]
    removed = len(items) - len(ok)
    if len(ok) >= 4:
        med = _quantile([x[1] for x in ok], 0.5) or 0
        if med > 0:
            keep = [x for x in ok if 0.4 * med <= x[1] <= 2.5 * med]
            removed += len(ok) - len(keep)
            ok = keep
    if len(ok) >= 5:
        q1, q3 = _quantile([x[0] for x in ok], 0.25), _quantile([x[0] for x in ok], 0.75)
        iqr = q3 - q1
        lo, hi = q1 - 1.5 * iqr, q3 + 1.5 * iqr
        keep = [x for x in ok if lo <= x[0] <= hi]
        if len(keep) >= 3:
            removed += len(ok) - len(keep)
            ok = keep
    return ok, removed


def predict_hot(d, h0, h1):
    """d の日の h0〜h1 時に使うお湯の予想（L）：直近4週間の同じ種類の日（平日／休日）の平均。少なければ全部の日。
    0L の日や、極端に多い・少ない日は除いて計算する（hot_clean）"""
    days = energy.get("days") or {}
    typ = hot_day_type(d)
    same, other = [], []
    for i in range(1, 29):
        dd = d - timedelta(days=i)
        if dd >= date.today():
            continue
        rec = days.get(dd.isoformat())
        if not rec:
            continue
        v, hourly = hot_used(rec, h0, h1)
        if v is None:
            continue
        tot = rec.get("hot_use_l")
        if tot is None and rec.get("hot_h"):
            tot = sum(rec["hot_h"])
        (same if hot_day_type(dd) == typ else other).append((v, float(tot or 0), hourly))
    same_c, rem_s = hot_clean(same)
    if len(same_c) >= 3:
        use, removed, kind = same_c, rem_s, ("休日" if typ == "holiday" else "平日")
    else:
        use, removed = hot_clean(same + other)
        kind = "すべての日"
    if not use:
        return None
    vals = [v for v, _, _ in use]
    base = sum(vals) / len(vals)
    # 翌日などの予想気温が、ふだん（学んだ日々の平均）より寒ければ多め、暖かければ少なめにする
    f, info = temp_factor(d) if d >= date.today() else (1.0, None)
    return {"liters": round(base * f), "base": round(base), "factor": f, "temp": info, "max": round(max(vals)), "days": len(vals), "removed": removed,
            "type": kind, "hourly": sum(1 for _, _, h in use if h), "p75": round((_quantile(vals, 0.75) or base) * f)}


def evening_end_hour(d):
    """夕方に用意したお湯を使う終わりの時刻（d の0時からの時間。24 を超えると翌日）：
    今夜の沸き上げを始める時刻（夜の沸き上げの計画があればその時刻、無ければ夜の始まり）"""
    h0 = int(conf.get("prep_hour", 17))
    end = max(h0 + 1, min(24, int(conf.get("night_start_hour", 23))))
    nh = state.get("night_heat") or {}
    if nh.get("start"):
        st = datetime.fromtimestamp(nh["start"])
        if st.date() == d + timedelta(days=1):
            end = max(end, min(24 + 9, 24 + st.hour))
        elif st.date() == d and st.hour > h0:
            end = max(end, st.hour)
    return end


def predict_span(d, h0, h1):
    """h0〜h1 時（h1 は 24 を超えてよい＝翌日の朝まで）の予想。日をまたぐときは2日分を足す"""
    if h1 <= 24:
        return predict_hot(d, h0, h1)
    a = predict_hot(d, h0, 24)
    b = predict_hot(d + timedelta(days=1), 0, h1 - 24)
    if a is None or b is None:
        return a or b
    out = dict(a)
    for k in ("liters", "base", "max", "p75"):
        out[k] = (a.get(k) or 0) + (b.get(k) or 0)
    return out


# ================= 気温による、お湯の使い方・冷めて減る量の学習 =================
# 沸かしたお湯は、外気との温度差に比例して冷める（残りのお湯の量が減る）。寒い日はお湯を多く使う。
# 記録（1時間ごとの残りのお湯・使った量・外気温）から、この2つを学び、翌日の気温の予報で予想を直す。
LOSS_DEFAULT = 0.017  # 冷めて減る量の目安（L／時／℃）：460L のタンクで外気との差 55℃ のとき、1時間に約 1L


def learn_loss():
    """冷めて減る量（L／時／℃）を学ぶ：沸き上げもお湯の使用もほとんど無い1時間に、残りのお湯が減った量 ÷ (タンクの温度 − 外気温)。
    直近30日の中央値。記録が少なければ目安の値"""
    days = energy.get("days") or {}
    t_tank = tank_temp_eff()[0]
    samples = []
    for i in range(1, 31):
        d = (date.today() - timedelta(days=i)).isoformat()
        rec = days.get(d) or {}
        rh, hh, uh, th = rec.get("remain_h"), rec.get("heat_h"), rec.get("hot_h"), rec.get("t_h")
        if not (rh and hh and uh and th):
            continue
        for h in range(23):
            if rh[h] is None or rh[h + 1] is None or hh[h] or hh[h + 1] or (uh[h] or 0) > 2 or th[h] is None:
                continue
            dt = t_tank - th[h]
            if dt < 10:
                continue
            samples.append(max(0.0, rh[h] - rh[h + 1]) / dt)
    if len(samples) < 12:
        return {"k": LOSS_DEFAULT, "n": len(samples), "how": "目安（記録がたまると、このお宅の値に変わります）"}
    k = _quantile(samples, 0.5)
    k = max(0.002, min(0.08, k))
    return {"k": round(k, 4), "n": len(samples), "how": f"記録 {len(samples)} 時間分から"}


def learn_draw_ratio():
    """使ったお湯（AiSEG2 の使用量・蛇口で混ぜた後の量）1L で、タンクの残りのお湯（エコキュートが知らせる量）が何L減るかを学ぶ。
    エコキュートの残湯量は、タンクの熱いお湯の量で知らせる機種が多く、蛇口のお湯（約40℃）より少なく減る。
    沸き上げの無い1時間で、20L 以上使った時間の「残りの減り − 冷めて減る分」÷「使った量」の中央値（直近30日）。記録が少なければ 1"""
    days = energy.get("days") or {}
    k = learn_loss()["k"]
    t_tank = tank_temp_eff()[0]
    samples = []
    for i in range(1, 31):
        rec = days.get((date.today() - timedelta(days=i)).isoformat()) or {}
        rh, hh, uh, th = rec.get("remain_h"), rec.get("heat_h"), rec.get("hot_h"), rec.get("t_h") or [None] * 24
        if not (rh and hh and uh):
            continue
        for h in range(23):
            if rh[h] is None or rh[h + 1] is None or hh[h] or hh[h + 1] or (uh[h] or 0) < 20:
                continue
            loss = k * max(0.0, t_tank - (th[h] if th[h] is not None else 15))
            samples.append(max(0.0, rh[h] - rh[h + 1] - loss) / uh[h])
    if len(samples) < 10:
        return {"r": 1.0, "n": len(samples), "how": "記録がたまるまでは 1:1"}
    r = max(0.3, min(1.5, _quantile(samples, 0.5)))
    return {"r": round(r, 2), "n": len(samples), "how": f"記録 {len(samples)} 時間分から"}


def learn_usage_temp(typ):
    """1日に使うお湯（L）と、その日の平均気温の関係を学ぶ（直近60日の同じ種類の日。最小二乗法）。
    戻り値：{a, b, n, t_avg}（使う量 ≒ a + b × 平均気温）。日数が少ない・気温の幅が小さいときは None"""
    days = energy.get("days") or {}
    pts = []
    for i in range(1, 61):
        dd = date.today() - timedelta(days=i)
        rec = days.get(dd.isoformat()) or {}
        tot = rec.get("hot_use_l")
        if tot is None and rec.get("hot_h"):
            tot = sum(rec["hot_h"])
        if rec.get("t_mean") is None or not tot:
            continue
        pts.append((float(tot), float(tot), rec["t_mean"], hot_day_type(dd) == typ))
    # 同じ種類の日（平日／休日）が10日に足りなければ、全部の日で学ぶ（気温による増え方は、どちらもあまり変わらないため）
    same = [x for x in pts if x[3]]
    use = same if len(same) >= 10 else pts
    # 0L の日や極端な日を除く（hot_clean は（その時間帯の量, 1日の合計, …）の形）
    clean, _ = hot_clean([(a, b, t) for a, b, t, _ in use])
    xs = [t for _, _, t in clean]
    ys = [a for a, _, _ in clean]
    if len(xs) < 10 or max(xs) - min(xs) < 4:
        return None
    mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
    sxx = sum((x - mx) ** 2 for x in xs)
    b = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx
    a = my - b * mx
    return {"a": a, "b": b, "n": len(xs), "t_avg": mx}


def forecast_mean(d):
    """d の日の平均気温の予報（℃）。分からなければ None"""
    temps = outdoor_temps()
    vals = [temps.get(f"{d.isoformat()}T{h:02d}") for h in range(24)]
    vals = [v for v in vals if v is not None]
    return round(sum(vals) / len(vals), 1) if len(vals) >= 18 else None


def temp_factor(d):
    """d の日の予想気温で、お湯の使う量の予想を何倍にするか（0.7〜1.4）。学べていなければ 1"""
    if not conf.get("hot_temp_learn", True):
        return 1.0, None
    lr = learn_usage_temp(hot_day_type(d))
    tf = forecast_mean(d)
    if not lr or tf is None:
        return 1.0, {"t_forecast": tf, "learned": bool(lr)}
    base = lr["a"] + lr["b"] * lr["t_avg"]
    want = lr["a"] + lr["b"] * tf
    if base <= 0:
        return 1.0, None
    f = max(0.7, min(1.4, want / base))
    return round(f, 3), {"t_forecast": tf, "t_avg": round(lr["t_avg"], 1), "per_deg": round(-lr["b"], 1), "days": lr["n"], "factor": round(f, 3)}


def loss_liters(start, end):
    """start から end までに、冷めて減るお湯の量（L）の予想：k × Σ（タンクの温度 − 外気温の予報）"""
    if end <= start:
        return 0.0
    k = learn_loss()["k"]
    temps = outdoor_temps()
    t_tank = tank_temp_eff()[0]
    tot, t = 0.0, start
    while t < end:
        dh = min(1.0, (end - t).total_seconds() / 3600)
        tot += k * max(0.0, t_tank - temp_at(t, temps)) * dh
        t += timedelta(hours=dh)
    return tot


def hot_extra_for(d, part):
    ex = [x for x in conf.get("hot_extra") or [] if x.get("date") == d.isoformat() and (x.get("part") or "evening") == part]
    return sum(int(x.get("liters") or 0) for x in ex), "・".join(x.get("note") for x in ex if x.get("note"))


def heat_rate():
    """沸き上げの速さ（L/時）：設定、または残りのお湯の増え方の記録（中央値）から。分からなければ 80L/時"""
    v = float(conf.get("heat_rate_lph") or 0)
    if v > 0:
        return v, "設定"
    hist = energy.get("hot") or []
    rates = []
    for (t0, r0), (t1, r1) in zip(hist, hist[1:]):
        dt = (t1 - t0) / 3600
        if 0.05 <= dt <= 0.4 and r1 > r0:
            rates.append((r1 - r0) / dt)
    if len(rates) >= 4:
        rates.sort()
        return max(30.0, min(300.0, rates[len(rates) // 2])), "記録から"
    return 80.0, "目安"


def hot_margin():
    """予想に足す余裕（L）。「〇L より減らさない」を使っているときは、予想どおり使ってもその量が残るように、少なくともその量にする"""
    return max(int(conf.get("hot_margin_l") or 0), int(conf.get("hot_min_l") or 0))


MIN_HOT_LEAD = 30       # 決めた量の、これだけ手前（L）から沸かし始める
MIN_HOT_OVER = 80       # 決めた量より、これだけ多く（L）なるまで沸かす


def min_hot_check(eco, now):
    """「〇L より減らさない」：いま沸かし始めるべきか。(理由 or None, どこまで沸かすか L)
    お湯を使う速さは沸かす速さ（1時間に約100L）より速いので、残りが近づいたときと、
    これから3時間の予想の使い方に対して、1時間後に沸かし始めたのでは間に合わないときに始める"""
    low = int(conf.get("hot_min_l") or 0)
    remain, tank = (eco or {}).get("remain"), (eco or {}).get("tank")
    if low <= 0 or remain is None or not tank:
        return None, None
    low = min(low, int(tank * 0.8))
    need = []
    try:
        r = learn_draw_ratio()["r"]
        for h in (1, 2, 3):
            p = predict_span(now.date(), now.hour, now.hour + h)
            need.append(round(p["liters"] * r) if p else 0)
    except Exception as e:
        print("お湯の下限の見込みでエラー:", e, flush=True)
        need = [0, 0, 0]
    rate = heat_rate()[0]
    goal = min(int(tank * 0.95), low + MIN_HOT_OVER + max(0, round(need[2] - rate * 2)))
    if remain < low + MIN_HOT_LEAD:
        return f"残り {remain}L が下限の {low}L に近い", goal
    worst = min(remain + rate * i - n for i, n in enumerate(need))
    if worst < low:
        return f"残り {remain}L で、これから3時間に約{need[2]}L 使う予想のため、下限の {low}L を下回りそう", max(goal, min(int(tank * 0.95), remain + MIN_HOT_LEAD))
    return None, goal


def min_hot_tick(eco, now):
    """お湯の残りを、決めた量より減らさない。沸かしているあいだ True（ほかの沸き上げの制御は休む）"""
    st = state.get("min_heat") or {}
    if not eco or eco.get("remain") is None or not conf.get("eco_ip"):
        return bool(st.get("on"))
    why, goal = min_hot_check(eco, now)
    remain, t = eco["remain"], now.timestamp()
    if st.get("on"):
        target = max(st["target"], goal or 0) if why else st["target"]
        if goal is None or remain >= target:
            with lock:
                state["min_heat"] = {"on": False, "stopped_at": t}
            if state.get("night_stop"):
                eco_set(0xB0, b"\x43")
            else:
                eco_set(0xB0, b"\x41")
            log(f"お湯の下限：{remain}L になったので、沸き増しを終えました")
            return False
        st["target"] = target
        if not eco.get("heating") and t - st.get("sent", 0) > 600:
            st["sent"] = t
            eco_set(0xB0, b"\x42")
        state["status"] = f"お湯を {conf['hot_min_l']}L より減らさないように沸かしています（いま {remain}L → {target}L）"
        return True
    if not why or eco.get("heating") or not eco.get("can_manual", True) or t < st.get("snooze", 0) or t - st.get("failed", 0) < 300:
        return False
    if (state.get("prep") or {}).get("heating") or (state.get("night_heat") or {}).get("started"):
        return False  # ほかの沸き上げの途中（すぐ続きを沸かす）
    if guard["active"]:
        guard.update(active=False, over=0, under=0, cool_until=time.time() + 1800)
        log("沸き上げの一時停止をやめました（お湯の下限を守るため）")
    s_ = eco_caps["set"]
    if s_ is None or 0xC0 in s_:
        eco_set(0xC0, b"\x41")
    err = eco_set(0xB0, b"\x42")
    if err:
        state["min_heat"] = dict(st, failed=t)
        log(f"お湯の下限：沸かし始められませんでした（{err}）")
        return False
    with lock:
        state["min_heat"] = {"on": True, "target": goal, "sent": t}
        state.update(by_us=False, ensure=False)
    log(f"お湯の下限：{why}ので、沸かし始めました（{goal}L まで）")
    state["status"] = f"お湯を {conf['hot_min_l']}L より減らさないように沸かしています（いま {remain}L → {goal}L）"
    return True


def evening_need(d=None, h_from=None):
    """d（今日）の夕方に残しておくお湯：夕方（prep_hour 時）から今夜の沸き上げが始まるまでに使う予想＋余裕＋多めの日の分＋冷めて減る分。
    予想は、直近の同じ種類の日の平均と、多めの日寄りの値（上位25%）の大きい方。h_from を渡すと、その時刻からの残りの分"""
    d = d or date.today()
    ph = int(conf.get("prep_hour", 17))
    h0 = max(ph, int(h_from)) if h_from is not None else ph
    h1 = evening_end_hour(d)
    if h0 >= h1:
        h0 = h1 - 1
    p = predict_span(d, h0, h1)
    extra, note = hot_extra_for(d, "evening")
    margin = hot_margin()
    # 用意する時刻から、使い終わる時刻までに冷めて減る分も足す
    day0 = datetime.combine(d, datetime.min.time())
    loss = round(loss_liters(day0 + timedelta(hours=h0), day0 + timedelta(hours=h1)) * 0.5) if conf.get("hot_temp_learn", True) else 0
    if p is None:
        return {"date": d.isoformat(), "from": h0, "to": h1, "predicted": None, "margin": margin, "extra": extra, "note": note,
                "need": (margin + extra) or None, "how": "記録がまだありません"}
    use = max(p["liters"], p.get("p75") or 0)
    how = f"直近の{p['type']} {p['days']}日の平均" + (f"（0L や極端な {p['removed']}日を除く）" if p.get("removed") else "")
    if use > p["liters"]:
        how += f"より多めの日寄り（平均 {p['liters']}L → {use}L）"
    dr = learn_draw_ratio()
    tank_use = round(use * dr["r"])
    tank_extra = round(extra * dr["r"])
    if abs(dr["r"] - 1) >= 0.05:
        how += f"・使った 1L でタンクの残りは {dr['r']}L 減る（{dr['how']}）ので {use}L → {tank_use}L"
    # 夕方の時刻より前に湯はりをした日は、そのお湯を先に使っただけなので、予想から差し引く（沸かし足さない）
    bath = min(bath_early_liters(d), tank_use)
    if bath > 0:
        tank_use -= bath
        how += f"・夕方の時刻より前に湯はりで {bath}L 使ったので差し引き"
    return {"date": d.isoformat(), "from": h0, "to": h1, "predicted": tank_use, "tap": use, "avg": p["liters"], "max": p["max"], "margin": margin,
            "extra": tank_extra, "note": note, "need": tank_use + margin + tank_extra + loss, "how": how + temp_note(p), "loss": loss,
            "temp": p.get("temp"), "ratio": dr["r"]}


def temp_note(p):
    t = p.get("temp") or {}
    if not t or not t.get("factor") or abs(t["factor"] - 1) < 0.01:
        return ""
    return f"・明日の予想気温 {t['t_forecast']}℃（ふだん {t['t_avg']}℃）なので {round((t['factor'] - 1) * 100):+d}%"


def night_need(d):
    """「夜は止める」の夜に沸かす量：d（翌日）の朝（0時〜昼の沸き上げの始まり）に使う予想＋余裕＋多めの日の分"""
    h1 = max(1, min(24, int(conf.get("start_hour", 9))))
    p = predict_hot(d, 0, h1)
    extra, note = hot_extra_for(d, "morning")
    margin = hot_margin()
    # 夜に沸かし終わってから、朝に使い終わるまでに冷めて減る分（夜の安い時間の終わりごろに沸き終わるとして）
    day0 = datetime.combine(d, datetime.min.time())
    ne = int(conf.get("night_end_hour", 7))
    loss = round(loss_liters(day0 + timedelta(hours=min(ne, h1) - 1), day0 + timedelta(hours=h1))) if conf.get("hot_temp_learn", True) else 0
    if p is None:
        return {"date": d.isoformat(), "from": 0, "to": h1, "predicted": None, "margin": margin, "extra": extra, "note": note, "need": None,
                "how": "記録がまだありません"}
    dr = learn_draw_ratio()
    tank_use, tank_extra = round(p["liters"] * dr["r"]), round(extra * dr["r"])
    how = f"直近の{p['type']} {p['days']}日の平均" + (f"（0L や極端な {p['removed']}日を除く）" if p.get("removed") else "") + temp_note(p)
    if abs(dr["r"] - 1) >= 0.05:
        how += f"・タンクの残りに直すと ×{dr['r']}"
    return {"date": d.isoformat(), "from": 0, "to": h1, "predicted": tank_use, "tap": p["liters"], "max": p["max"], "margin": margin, "extra": tank_extra,
            "note": note, "need": tank_use + margin + tank_extra + loss, "how": how, "loss": loss, "temp": p.get("temp"), "ratio": dr["r"]}


def night_target_pct(d=None):
    """「夜は止める」で夜に沸かす量（%）。自動なら、翌朝の予想＋余裕から（20〜100%）。記録が無ければ設定の値"""
    base = int(conf.get("night_heat_pct", 50))
    tank = (state.get("eco") or {}).get("tank")
    if d is None:
        now = datetime.now()
        d = now.date() if now.hour < 12 else now.date() + timedelta(days=1)
    pct = base
    if conf.get("hot_auto") and tank:
        n = night_need(d)
        if n.get("need"):
            pct = max(20, min(100, -(-int(n["need"]) * 100 // tank)))
    # くもりの日：昼に沸かせない見込みの分を、夜に足す
    sp = state.get("solar_partial")
    if sp and sp.get("frac") and sp.get("date") == d.isoformat():
        pct = min(100, int(round(pct + (100 - pct) * (1 - sp["frac"]))))
    return pct


# ================= 夜の沸き上げの時刻を決める（冷める量と料金から、いちばん安い開始時刻） =================
_temps_cache = {"at": 0, "data": {}}
# 水道水の温度の目安（月ごと・℃）。沸かすのに要る熱の計算に使う
SUPPLY_TEMP = [7, 6, 8, 12, 16, 20, 23, 25, 24, 20, 15, 10]


def outdoor_temps():
    """外気温の予報（1時間ごと・℃）：{"YYYY-MM-DDTHH": 温度}。1時間ごとに読み直す"""
    if time.time() - _temps_cache["at"] < 3600:
        return _temps_cache["data"]
    lat, lon = conf.get("lat"), conf.get("lon")
    if lat is None or lon is None:
        return {}
    try:
        q = {"latitude": lat, "longitude": lon, "timezone": "Asia/Tokyo", "past_days": 31, "forecast_days": 3, "hourly": "temperature_2m"}
        with urllib.request.urlopen("https://api.open-meteo.com/v1/forecast?" + urllib.parse.urlencode(q), timeout=20) as r:
            h = json.load(r).get("hourly") or {}
        data = {t[:13]: v for t, v in zip(h.get("time") or [], h.get("temperature_2m") or []) if v is not None}
        _temps_cache.update(at=time.time(), data=data)
        # 過去の日の外気温（日ごとの平均と1時間ごと）を記録に残す（気温とお湯の関係を学ぶため）
        by_day = {}
        for k_, v_ in data.items():
            by_day.setdefault(k_[:10], [None] * 24)[int(k_[11:13])] = round(float(v_), 1)
        today_s = date.today().isoformat()
        with lock:
            for d_, hrs in by_day.items():
                if d_ >= today_s or None in hrs:
                    continue
                rec = energy.setdefault("days", {}).setdefault(d_, {})
                rec["t_h"] = hrs
                rec["t_mean"] = round(sum(hrs) / 24, 1)
    except Exception as e:
        print("外気温の予報を読めませんでした:", e, flush=True)
        # 読めないときは10分後にやり直す（画面の表示が毎回待たされないように）
        _temps_cache["at"] = time.time() - 3000
    return _temps_cache["data"]


def temp_at(dt, temps):
    v = temps.get(dt.strftime("%Y-%m-%dT%H"))
    if v is not None:
        return float(v)
    return 8.0 if dt.month in (12, 1, 2, 3) else 15.0 if dt.month in (4, 5, 10, 11) else 22.0


def cop_at(t_out):
    """ヒートポンプの効率（COP）の目安：外気温が低いほど下がる（7℃で約3.2、-7℃で約2.4）"""
    return max(1.5, min(5.0, 3.2 + 0.06 * (t_out - 7)))


_rate_cache = {}


def rate_at(dt):
    """その時刻の電気の単価（円/kWh・賦課金など込み）。プランが無ければ None"""
    k = (conf.get("tariff_plan"), dt.strftime("%Y-%m-%dT%H"))
    if k in _rate_cache:
        return _rate_cache[k]
    try:
        hh = [{"h": dt.strftime("%Y-%m-%dT%H"), "buy": 1000, "sell": 0}]
        cost_hours(hh)
        v = hh[0].get("rate")
    except Exception:
        v = None
    if len(_rate_cache) > 500:
        _rate_cache.clear()
    _rate_cache[k] = v
    return v


def night_window(now):
    """今夜の安い時間：(始まり, 終わり)。始まりは night_start_hour、終わりは night_end_hour（翌朝）"""
    ns, ne = night_start_h(), int(conf.get("night_end_hour", 7))
    base = now.date() if now.hour >= 12 else now.date() - timedelta(days=1)
    start = datetime.combine(base, datetime.min.time()) + timedelta(hours=ns)
    end = datetime.combine(base + timedelta(days=1), datetime.min.time()) + timedelta(hours=ne)
    return start, end


def plan_night_heat(liters, now=None):
    """liters（L）を今夜沸かすときの、いちばん安い開始時刻を選ぶ。
    費用 ＝ 沸かす電気（熱 ÷ その時刻の外気温での COP × 単価）＋ 沸かし終わりから朝までに冷める分を補う電気。
    早く沸かすほど朝までに冷める分が増えるので、料金が同じなら遅いほうが安い。外気温が下がると COP も下がるので、それも比べる"""
    now = now or datetime.now()
    w0, w1 = night_window(now)
    rate_lph, _ = heat_rate()
    hours = max(0.0, liters) / max(30.0, rate_lph)
    temps = outdoor_temps()
    t_tank = tank_temp_eff()[0]
    t_in = SUPPLY_TEMP[(w1.month - 1) % 12]
    q_total = max(0.0, liters) * 4.186 * max(10.0, t_tank - t_in) / 3600  # 沸かすのに要る熱（kWh）
    k = float(conf.get("tank_loss_w_per_k") or 1.0) / 1000                 # kW/℃
    earliest = max(w0, now.replace(second=0, microsecond=0))
    latest = w1 - timedelta(hours=hours + 0.25)                             # 朝の15分前に沸き終わる
    if latest <= earliest:
        return {"start": earliest.timestamp(), "end": (earliest + timedelta(hours=hours)).timestamp(), "liters": round(liters),
                "hours": round(hours, 2), "how": "時間が足りないので、すぐに沸かします", "compare": []}
    step = timedelta(minutes=15)

    def cost(st):
        yen = kwh = 0.0
        t = st
        left = hours
        while left > 1e-6:
            dh = min(0.25, left)
            t_out = temp_at(t, temps)
            e = q_total * (dh / hours) / cop_at(t_out)
            r = rate_at(t)
            kwh += e
            yen += e * (r if r is not None else 0)
            t += timedelta(hours=dh)
            left -= dh
        fin = t
        # 沸き終わりから朝（w1）までに冷める熱 → 次の夜に補うとして、その分の電気代
        loss_th = 0.0
        t = fin
        while t < w1:
            loss_th += k * max(0.0, t_tank - temp_at(t, temps)) * 0.25
            t += timedelta(minutes=15)
        r_n = rate_at(w0) or 0
        loss_e = loss_th / cop_at(temp_at(w1, temps))
        return yen + loss_e * r_n, kwh + loss_e, loss_th
    rows, t = [], earliest
    while t <= latest:
        c, kw, loss = cost(t)
        rows.append((t, c, kw, loss))
        t += step
    # いちばん安い時刻。ただし差が night_late_tol_yen 円以内なら、できるだけ遅い時刻にする
    low = min(r[1] for r in rows)
    tol = float(conf.get("night_late_tol_yen", 1.0) or 0)
    best = [r for r in rows if r[1] <= low + tol][-1]
    first = rows[0]
    bt = best[0]
    return {"start": bt.timestamp(), "end": (bt + timedelta(hours=hours)).timestamp(), "liters": round(liters), "hours": round(hours, 2),
            "yen": round(best[1], 1), "kwh": round(best[2], 2), "loss_kwh": round(best[3], 2),
            "early_yen": round(first[1], 1), "early_start": first[0].timestamp(), "saving_yen": round(first[1] - best[1], 1),
            "rate_now": rate_at(bt), "t_out": round(temp_at(bt, temps), 1), "min_yen": round(low, 1),
            "choices": [{"start": r[0].strftime("%H:%M"), "yen": round(r[1], 1)} for r in rows[::4]],
            "how": f"{bt.strftime('%H:%M')} から約{hours:.1f}時間（{w1.strftime('%H:%M')} の15分前までに沸き終わる）"}


def night_heat_target(sunny):
    """今夜沸かす量（L）。晴れなら翌朝の分（「夜は止める」の目標）、晴れなければ翌日1日分（予想＋余裕）。予想が無ければ満タン"""
    tank = (state.get("eco") or {}).get("tank") or 0
    d = plan_target()
    if sunny:
        return tank * night_target_pct(d) // 100 if tank else None
    if conf.get("hot_auto"):
        p = predict_hot(d, 0, 24)
        if p:
            ex = sum(hot_extra_for(d, part)[0] for part in ("morning", "evening"))
            # 沸き終わり（朝）から夜まで、使う量が減るにつれて冷める量も減るので半分を見込む
            day0 = datetime.combine(d, datetime.min.time())
            loss = loss_liters(day0 + timedelta(hours=int(conf.get("night_end_hour", 7))), day0 + timedelta(hours=night_start_h())) * 0.5 \
                if conf.get("hot_temp_learn", True) else 0
            return min(int(tank * 0.98) if tank else 10 ** 6, int(p["liters"] + hot_margin() + ex + loss))
    return int(tank * 0.98) if tank else None


def night_heat_tick(eco, now):
    """夜の沸き上げ（できるだけ遅く）：決めた時刻に手動で沸かし始め、目標の量になったら止める"""
    nh = state.get("night_heat")
    if not nh or not eco or eco.get("remain") is None:
        return
    remain = eco["remain"]
    w0, w1 = night_window(now)
    if now.timestamp() > nh.get("until", 0):
        if nh.get("started") and eco.get("heating"):
            eco_set(0xB0, b"\x43")
        log("夜の沸き上げ：朝の時間を過ぎたので終わりにしました" + (f"（{remain}L）" if nh.get("started") else "（沸かしませんでした）"))
        state["night_heat"] = None
        return
    target = int(nh["target"])
    if not nh.get("started"):
        # 残りのお湯に合わせて、15分ごとに開始時刻を見直す
        if time.time() - nh.get("planned_at", 0) > 900:
            pl = plan_night_heat(max(0, target - remain), now)
            nh.update(plan=pl, start=pl["start"], planned_at=time.time())
        if remain >= target:
            nh["status"] = f"もう {remain}L あるので沸かしません（目標 {target}L）"
            return
        if now.timestamp() >= nh["start"]:
            s_ = eco_caps["set"]
            if s_ is None or 0xC0 in s_:
                eco_set(0xC0, b"\x41")
            err = eco_set(0xB0, b"\x42")
            if not err:
                nh.update(started=True, started_at=time.time(), resent=time.time())
                pl = nh.get("plan") or {}
                log(f"夜の沸き上げを始めました：{remain}L → {target}L（約{pl.get('hours', 0)}時間"
                    + (f"・23時から沸かすより約{pl['saving_yen']}円安い見込み" if pl.get("saving_yen") else "") + "）")
            else:
                log(f"夜の沸き上げを始められませんでした（{err}）")
        return
    if remain >= target:
        eco_set(0xB0, b"\x43")
        with lock:
            state["night_stop"] = True
            state["night_heat"] = None
        log(f"夜の沸き上げを終えました（{remain}L・目標 {target}L）。止めたままにします")
        return
    if not eco.get("heating") and time.time() - nh.get("resent", 0) > 600 and not guard["active"]:
        nh["resent"] = time.time()
        eco_set(0xB0, b"\x42")


def schedule_night_heat(sunny):
    """毎日の設定のあと：今夜沸かすなら、量と開始時刻を決める（「夜は止める」の方式・できるだけ遅く がオンのとき）"""
    target = night_heat_target(sunny)
    if target is None:
        return None
    eco = state.get("eco") or {}
    now = datetime.now()
    remain = eco.get("remain") or 0
    # 夜までに使う分を引いておく（夕方〜夜のお風呂など）
    w0, w1 = night_window(now)
    if now < w0:
        p = predict_hot(now.date(), now.hour, min(24, w0.hour if w0.date() == now.date() else 24))
        if p:
            remain = max(0, remain - p["liters"])
    pl = plan_night_heat(max(0, target - remain), now)
    with lock:
        state["night_heat"] = {"target": int(target), "start": pl["start"], "plan": pl, "planned_at": time.time(),
                               "until": (w1 + timedelta(hours=1)).timestamp(), "started": False, "sunny": bool(sunny)}
    return pl


def hot_plan_public():
    now = datetime.now()
    nd = now.date() if now.hour < 12 else now.date() + timedelta(days=1)
    rate, how = heat_rate()
    ev = evening_need(now.date() if now.hour < int(conf.get("night_start_hour", 23)) else now.date() + timedelta(days=1))
    ng = night_need(nd)
    tank = (state.get("eco") or {}).get("tank")
    if tank and ng.get("need"):
        ng["pct"] = night_target_pct(nd)
    lo = learn_loss()
    tomorrow = date.today() + timedelta(days=1)
    lr = learn_usage_temp(hot_day_type(tomorrow))
    f, tinfo = temp_factor(tomorrow)
    learn = {"loss_k": lo["k"], "loss_n": lo["n"], "loss_how": lo["how"],
             "loss_day_l": round(lo["k"] * max(0.0, tank_temp_eff()[0] - (forecast_mean(tomorrow) or 10)) * 24),
             "usage_per_deg": round(-lr["b"], 1) if lr else None, "usage_days": lr["n"] if lr else 0,
             "tomorrow_t": forecast_mean(tomorrow), "tomorrow_factor": f, "enabled": bool(conf.get("hot_temp_learn", True))}
    try:
        dt_, dh_ = day_store_target(now)
        day_store = {"target": dt_, "how": dh_, "on": bool(conf.get("hot_store_tomorrow", True))}
    except Exception:
        day_store = None
    return {"evening": ev, "night": ng, "rate_lph": round(rate), "rate_how": how, "prep": state.get("prep"), "night_heat": state.get("night_heat"), "learn": learn,
            "day_store": day_store,
            "extra": [x for x in conf.get("hot_extra") or [] if x.get("date", "") >= date.today().isoformat()]}


def prep_cancel(now=None):
    """夕方の沸き上げを手でやめる：沸かしていれば止めて、その日はもう夕方の沸き上げをしない"""
    now = now or datetime.now()
    st = state.get("prep") or {}
    if st.get("date") != now.date().isoformat():
        st = {"date": now.date().isoformat(), "heating": False}
    was = st.get("heating")
    st["cancelled"] = now.strftime("%H:%M")
    st["heating"] = False
    st["stopped_at"] = time.time()
    state["prep"] = st
    with lock:
        state["ensure"] = False
    if was and conf.get("eco_ip"):
        (eco_pause if state.get("night_stop") else eco_auto)("夕方の沸き上げを手でやめました")
    log("夕方の沸き上げを手でやめました（今日はもう夕方の沸き上げをしません）" + ("" if was else "（沸かしてはいませんでした）"))
    return st


def prep_resume(now=None):
    """「やめる」を取り消して、夕方の沸き上げの見張りに戻す"""
    st = state.get("prep") or {}
    st.pop("cancelled", None)
    st.pop("status", None)
    state["prep"] = st
    log("夕方の沸き上げの見張りに戻しました")
    return st


def prep_tick(eco, now):
    """夕方の準備：prep_hour 時に「今夜の沸き上げまでに使う予想＋余裕」が残っているようにする。足りなければ、間に合う時刻から沸かす。
    夕方の時刻を過ぎても、今夜の沸き上げが始まるまでは見張り、残りが「そこからの予想＋余裕」を下回ったら沸かし足す。
    この沸き上げは、買電が多いときの一時停止より優先する（お湯切れを防ぐため）"""
    if not conf.get("hot_auto") or not eco or eco.get("remain") is None:
        return
    ph = int(conf.get("prep_hour", 17))
    remain = eco["remain"]
    st = state.get("prep") or {}
    if st.get("date") != now.date().isoformat():
        st = {"date": now.date().isoformat(), "heating": False}
    d0 = datetime.combine(now.date(), datetime.min.time())
    end_h = evening_end_hour(now.date())
    end_at = d0 + timedelta(hours=end_h)
    in_evening = now >= d0 + timedelta(hours=ph)
    if in_evening and now >= end_at:
        st["heating"] = False
        state["prep"] = st
        return
    # 手でやめたら、その日はもう夕方の沸き上げをしない
    if st.get("cancelled"):
        st["heating"] = False
        st["status"] = f"{st['cancelled']} に手でやめました（今日は夕方の沸き上げをしません）"
        state["prep"] = st
        return
    # 夕方の時刻に目標まで用意できた後は、その日の計画（夕方の時刻の予想＋余裕）を基準にする。
    # お湯を使って減っても、使った分は予想のうちなので沸かし足さない。予想と余裕を使い切って、
    # なお「残りの予想」より少なくなったときと、ほとんど空（タンクの10%未満。予想より多く使った日は20%未満）のときだけ沸かし足す。
    met = st.get("met")
    if in_evening and not met and not st.get("heating") and st.get("target") and remain >= st["target"] - 5:
        base_need = evening_need(now.date(), None)
        met = st["met"] = {"at": now.strftime("%H:%M"), "remain": remain, "target": st["target"],
                           "predicted": int(base_need.get("predicted") or 0), "loss": int(base_need.get("loss") or 0), "used": 0}
        log(f"夕方の準備：{met['at']} に {remain}L あり、目標 {st['target']}L に届いています（このあと使って減っても、予想の範囲なら沸かし足しません）")
    if met:
        last = st.get("last_remain")
        if last is not None and remain < last and not eco.get("heating"):
            met["used"] += last - remain
        st["last_remain"] = remain
        st["need"] = met["target"]
        st["until"] = end_at.strftime("%H:%M") if end_h < 24 else f"翌{end_h - 24}:00"
        tank = eco.get("tank") or 0
        left_pred = max(0, met["predicted"] - met["used"])
        # 予想より多く使っているときは、ほとんど空になる前（タンクの20%）から沸かし足す。予想の範囲なら10%まで待つ
        low_pct = HOT_SHORT_PCT if met["used"] > met["predicted"] else 10
        low = tank * low_pct // 100
        floor = max(left_pred, low)
        st["floor"] = floor
        st["short"] = max(0, floor - remain)
        if st.get("heating"):
            if remain >= floor + 20 or now >= end_at:
                st["heating"] = False
                st["stopped_at"] = time.time()
                (eco_pause if state.get("night_stop") else eco_auto)(f"夕方の準備：{remain}L になりました（残りの予想 {floor}L）")
                state["ensure"] = False
            state["prep"] = st
            return
        if remain >= floor or time.time() - st.get("stopped_at", 0) < 1800 or eco.get("heating") or not eco.get("can_manual", True):
            state["prep"] = st
            return
        target = floor + 20
        why = (f"予想（{met['predicted']}L）と余裕を使い切り、今夜の沸き上げ（{st['until']}）までの残りの予想 {left_pred}L より少なくなった"
               if left_pred >= low else f"予想より多く使い、お湯が少なくなった（タンクの{low_pct}%未満）" if low_pct > 10
               else "お湯がほとんど残っていない（タンクの10%未満）")
        st["target"] = target
    else:
        need = evening_need(now.date(), now.hour if in_evening else None)
        why = None
    if met:
        if guard["active"]:
            guard_release("夕方のお湯が足りないため（お湯切れを防ぐ）", cool=1800)
        s_ = eco_caps["set"]
        if s_ is None or 0xC0 in s_:
            eco_set(0xC0, b"\x41")
        err = eco_set(0xB0, b"\x42")
        if not err:
            st["heating"] = True
            with lock:
                state["by_us"] = True
                state["ensure"] = True
            log(f"夕方の準備：{why}ため、いま {remain}L から沸かし足します（{target}L まで）")
        else:
            log(f"夕方の準備：沸かし始められませんでした（{err}）")
        state["prep"] = st
        return
    st["need"] = need.get("need")
    st["until"] = end_at.strftime("%H:%M") if end_h < 24 else f"翌{end_h - 24}:00"
    if not need.get("need"):
        state["prep"] = st
        return
    tank = eco.get("tank") or need["need"]
    target = min(int(need["need"]), int(tank * 0.98))
    st["target"] = target
    rate, _ = heat_rate()
    short = target - remain
    st["short"] = max(0, short)
    if st.get("heating"):
        # 沸かしている：目標まで沸いたら（または今夜の沸き上げの時刻になったら）やめる
        if remain < target and not eco.get("heating") and time.time() - st.get("resent", 0) > 600:
            # ほかの設定（「夜は止める」を自動に戻す・買電の一時停止など）で止まったときは、もう一度沸かす
            st["resent"] = time.time()
            eco_set(0xB0, b"\x42")
        if remain >= target or now >= end_at:
            st["heating"] = False
            st["stopped_at"] = time.time()
            (eco_pause if state.get("night_stop") else eco_auto)(
                f"夕方の準備：{remain}L になりました（目標 {target}L）" if remain >= target else "今夜の沸き上げの時刻になったため")
            state["ensure"] = False
        state["prep"] = st
        return
    # 少しの不足では沸かさない（細かく入れたり切ったりしないように）。止めてから30分は沸かし直さない
    if short < 20 or time.time() - st.get("stopped_at", 0) < 1800:
        state["prep"] = st
        return
    if in_evening:
        start_at = now  # 夕方を過ぎて足りなくなった：すぐ沸かし足す
        why = f"今夜の沸き上げ（{st['until']}）までに使う予想 {need['predicted'] or 0}L ＋ 余裕 {need['margin']}L"
    else:
        # 間に合うように始める時刻：足りない量 ÷ 沸かす速さ ＋ 15分の余裕
        lead_h = short / rate + 0.25
        start_at = d0 + timedelta(hours=ph - lead_h)
        why = f"夕方〜今夜の沸き上げ（{st['until']}）までに使う予想 {need['predicted'] or 0}L ＋ 余裕 {need['margin']}L"
    st["start_at"] = start_at.strftime("%H:%M")
    if now >= start_at and not eco.get("heating") and eco.get("can_manual", True):
        if guard["active"]:
            guard_release("夕方のお湯が足りないため（お湯切れを防ぐ）", cool=1800)
        s_ = eco_caps["set"]
        if s_ is None or 0xC0 in s_:
            eco_set(0xC0, b"\x41")
        err = eco_set(0xB0, b"\x42")
        if not err:
            st["heating"] = True
            with lock:
                state["by_us"] = True
                state["ensure"] = True
            log(f"夕方の準備：{why}" + (f" ＋ 多めの日 {need['extra']}L" if need["extra"] else "")
                + f" に対して、いま {remain}L なので沸かし始めました（目標 {target}L）")
        else:
            log(f"夕方の準備：沸かし始められませんでした（{err}）")
    state["prep"] = st


# ---- 買電が多いときはお湯を沸かさない ----
guard = {"active": False, "since": 0, "over": 0, "under": 0, "mode": None, "buy_before": None, "eco_w": None,
         "cool_until": 0, "last_pause": 0, "reason": ""}


def guard_level_kw():
    v = float(conf.get("heat_guard_kw") or 0)
    if v > 0:
        return v, "設定"
    d = demand_state.get("last") or {}
    if d.get("target") == "buy" and d.get("warn_kw"):
        return float(d["warn_kw"]), "30分の電力の注意の値"
    return 3.0, "目安"


HOT_SHORT_PCT = 20      # 残りがこれより少なければ「お湯が足りない」とみなす（%）
HOT_SHORT_AHEAD_H = 3   # この時間のうちに使う予想より残りが少なければ「足りない」とみなす


def hot_short(eco, now=None):
    """お湯が足りなくなりそうか。足りなくなりそうなら理由、そうでなければ None（このときは、買電が多くても沸き上げを止めない）：
    ・残りがタンクの20%未満
    ・この1時間と同じ勢いで使うと、あと1時間で20%未満になる
    ・これから3時間に使う予想（過去の記録から）より残りが少ない（お湯の量の自動がオンのとき）"""
    remain, tank = (eco or {}).get("remain"), (eco or {}).get("tank")
    if remain is None or not tank:
        return None
    if remain * 100 < tank * HOT_SHORT_PCT:
        return f"残り {remain}L（{remain * 100 // tank}%）"
    low = int(conf.get("hot_min_l") or 0)
    if low and remain < low + MIN_HOT_LEAD:
        return f"残り {remain}L が下限の {low}L に近い"
    cut = time.time() - 3600
    with lock:
        rs = [p[1] for p in energy.get("hot") or [] if p[0] >= cut] + [remain]
    used = sum(max(0, a - b) for a, b in zip(rs, rs[1:]))
    # 1分ごとの値は数Lずつ上下にゆれるので、はじめと終わりの差でも確かめる（沸かしながら使っているときは、使った分だけを見る）
    if used >= 40 and rs[0] - remain < 20 and not (eco or {}).get("heating"):
        used = 0
    if used >= 40 and (remain - used) * 100 < tank * HOT_SHORT_PCT:
        return f"この1時間に約{round(used)}L 使い、残り {remain}L"
    if conf.get("hot_auto"):
        now = now or datetime.now()
        try:
            p = predict_span(now.date(), now.hour, now.hour + HOT_SHORT_AHEAD_H)
            need = round(p["liters"] * learn_draw_ratio()["r"]) if p else 0
        except Exception as e:
            print("お湯が足りるかの見込みでエラー:", e, flush=True)
            need = 0
        if need and remain < need:
            return f"残り {remain}L がこれから{HOT_SHORT_AHEAD_H}時間に使う予想 {need}L より少ない"
    return None


def guard_tick(eco, surplus, step_s):
    """買電が多いあいだは沸き上げを止める（沸き上げ自動設定 B0=0x43）。下がったら、止める前の設定（自動／手動沸き増し）に戻す。
    お湯が足りなくなりそうなとき（hot_short）は、買電が多くても止めず、止めていたら沸かし直す。止めるのは1時間まで（湯切れを防ぐ）"""
    guard["short"] = None
    if not conf.get("heat_guard") or not eco or not eco.get("can_manual", True) or surplus is None:
        if guard["active"]:
            guard_release("見張りをやめたため")
        return
    if (state.get("min_heat") or {}).get("on"):
        return  # お湯の下限を守るために沸かしているあいだは止めない
    if (state.get("prep") or {}).get("heating"):
        # 夕方の準備（お湯が足りない）で沸かしているあいだは止めない
        if guard["active"]:
            guard_release("夕方のお湯が足りないため（お湯切れを防ぐ）", cool=1800)
        return
    buy_w = max(0.0, -surplus)
    level_kw, how = guard_level_kw()
    d = demand_state.get("last") or {}
    demand_hot = d.get("target") == "buy" and d.get("warn_kw") and (d.get("projected_kw") or 0) > d["warn_kw"]
    over = buy_w >= level_kw * 1000 or demand_hot
    now = time.time()
    short = hot_short(eco)
    if not guard["active"]:
        guard["over"] = guard["over"] + step_s if over and eco.get("heating") else 0
        if short and guard["over"] >= 60:
            guard["short"] = short
            if not guard.get("short_logged") or now - guard["short_logged"] > 3600:
                guard["short_logged"] = now
                log(f"買電が多い（{buy_w / 1000:.1f}kW）ですが、お湯が足りなくなりそうなので沸かし続けます（{short}）")
        elif guard["over"] >= 60 and now >= guard["cool_until"]:
            mode = b"\x42" if eco.get("manual") else b"\x41"
            if not eco_set(0xB0, b"\x43"):
                guard.update(active=True, since=now, under=0, mode=mode, buy_before=buy_w, eco_w=None, last_pause=now,
                             reason=(f"30分の電力が {d.get('projected_kw')}kW になりそう" if demand_hot and buy_w < level_kw * 1000
                                     else f"買電 {buy_w / 1000:.1f}kW"))
                log(f"買電が多いので沸き上げを一時停止しました（{guard['reason']}・目安 {level_kw:.1f}kW：{how}）")
        return
    if short:
        guard_release(f"買電が多くても沸かします：お湯が足りなくなりそうなため（{short}）", cool=1800, short=True)
        return
    # 止めている：止めた直後の買電の下がり方から、エコキュートの電力を覚える（戻したらまた上がるので、その分を見込む）
    if guard["eco_w"] is None and now - guard["since"] >= 120:
        guard["eco_w"] = max(500.0, min(4000.0, (guard["buy_before"] or 0) - buy_w)) if guard["buy_before"] else 1500.0
    eco_w = guard["eco_w"] or 1500.0
    # ほかの処理で沸き上げが戻されたら、止め直す
    if eco.get("heating") and now - guard["last_pause"] > 120:
        guard["last_pause"] = now
        eco_set(0xB0, b"\x43")
    resume_ok = buy_w + eco_w < level_kw * 1000 * 0.9 and not demand_hot
    guard["under"] = guard["under"] + step_s if resume_ok else 0
    if guard["under"] >= 300:
        guard_release(f"買電が {buy_w / 1000:.1f}kW に下がったため")
    elif now - guard["since"] > 3600:
        guard_release("1時間止めたため（お湯切れを防ぐため、しばらく止めません）", cool=1800)


def guard_release(reason, cool=0, short=False):
    mode = guard["mode"] or b"\x41"
    if short and mode == b"\x41" and state.get("night_stop"):
        # お湯が足りないときは「夜は止める」より優先して、自動の沸き上げに戻す
        state["night_stop"] = False
    # 止めているあいだに「「夜は止める」」（目標まで沸いた・晴れの夜）になったときは、止めたままにする
    if mode == b"\x41" and state.get("night_stop"):
        mode = b"\x43"
    err = eco_set(0xB0, mode)
    log(f"沸き上げの一時停止をやめました（{reason}）" if not err else f"沸き上げを元に戻せませんでした（{err}）")
    guard.update(active=False, over=0, under=0, cool_until=time.time() + cool)


def guard_public():
    lv, how = guard_level_kw()
    return {"enabled": bool(conf.get("heat_guard")), "active": guard["active"], "since": guard["since"] if guard["active"] else None,
            "reason": guard["reason"] if guard["active"] else "", "level_kw": round(lv, 2), "level_how": how,
            "eco_w": round(guard["eco_w"]) if guard["eco_w"] else None, "short": guard.get("short")}


def remain_pct(eco):
    r, t = (eco or {}).get("remain"), (eco or {}).get("tank")
    return r * 100 // t if r is not None and t else None


def night_start_h():
    """夜の沸き上げ（安い夜の時間）の始まり。0 時は 24 として扱う"""
    v = int(conf.get("night_start_hour", 23) or 23)
    return 24 if v in (0, 24) else v


def before_night(now=None):
    """夕方〜夜の沸き上げの時刻の前か（昼の時間帯のあと〜night_start_hour の前）"""
    now = now or datetime.now()
    return conf["start_hour"] <= now.hour < night_start_h()


def resume_at_night(eco_ok=True):
    """止めている沸き上げを、すぐ自動に戻さず、夜の沸き上げの時刻に自動へ戻す（夕方に高い電気で沸かさないため）"""
    with lock:
        state["night_resume"] = True


def stop_plan(sunny, name, eco, result):
    """このサーバーが夜の沸き上げを手動で止める（沸き上げ自動設定 B0=0x43「手動沸き上げ停止」）。
    翌日が晴れで、残りのお湯が十分なときだけ止める。止めたら、昼に余った電気で沸かす。夕方は自動に戻さず止めたままにし、
    次の毎日の設定で「今夜は沸かす」と決めたら、夜の沸き上げの時刻（night_start_hour）に自動へ戻す。"""
    s = eco_caps["set"]
    if s is not None and 0xB0 not in s:
        return result(True, "⚠ このエコキュートは、沸き上げの自動・停止を外から変えられない機種です（夜の沸き上げを止められません）", sunny)
    pct = remain_pct(eco)
    ns = night_start_h() % 24
    if not sunny:
        state["night_pending"] = False
        if conf.get("night_late") and (state.get("night_stop") or before_night()):
            # 夜はできるだけ遅く：冷める量と料金から開始時刻を決め、それまで止めておく
            eco_set(0xB0, b"\x43")
            state["night_stop"] = True
            state["night_resume"] = False
            pl = schedule_night_heat(False)
            if pl:
                return result(True, f"{name}は晴れない予報：今夜は {datetime.fromtimestamp(pl['start']).strftime('%H:%M')} から約{pl['liters']}L 沸かします"
                              + (f"（朝に近いほど冷める分が少なく、{ns}時から沸かすより約{pl['saving_yen']}円安い見込み）" if pl.get("saving_yen") else "（朝に近い時刻にして、冷める分を減らします）"), False)
        if state.get("night_stop"):
            if before_night():
                # 夕方はまだ止めたまま。夜の沸き上げの時刻に自動へ戻す
                resume_at_night()
                return result(True, f"{name}は晴れない予報：夜はいつもどおり沸かします（{ns}時に沸き上げを自動に戻します。それまでは止めたまま）", False)
            eco_set(0xB0, b"\x41")
            state["night_stop"] = False
        return result(True, f"{name}は晴れない予報：夜はいつもどおり沸かします（沸き上げ：自動）", False)
    target_pct = night_target_pct(plan_target())
    tank = (eco or {}).get("tank")
    lit = lambda q: f"{q}%（約{tank * q // 100}L）" if tank else f"{q}%"
    if pct is not None and pct < target_pct:
        # まだ少ないので、夜は目標の量まで沸かしてから止める（夕方に止めていれば、夜の沸き上げの時刻まで止めたまま）
        if conf.get("night_late"):
            eco_set(0xB0, b"\x43")
            with lock:
                state["night_stop"] = True
                state["night_resume"] = False
                state["night_pending"] = False
                state["plan_method"] = "stop"
            pl = schedule_night_heat(True)
            if pl:
                return result(True, f"{name}は晴れの予報：今夜は {datetime.fromtimestamp(pl['start']).strftime('%H:%M')} から {lit(target_pct)} まで沸かし（いま {lit(pct)}）、"
                                    f"昼の{conf['start_hour']}時から余った電気で沸かします" + (f"（{ns}時から沸かすより約{pl['saving_yen']}円安い見込み）" if pl.get("saving_yen") else ""), True)
        if state.get("night_stop") and before_night():
            resume_at_night()
            with lock:
                state["night_pending"] = True
                state["plan_method"] = "stop"
        else:
            eco_set(0xB0, b"\x41")
            with lock:
                state["night_pending"] = True
                state["night_stop"] = False
                state["plan_method"] = "stop"
        return result(True, f"{name}は晴れの予報：夜（{ns}時から）は {lit(target_pct)} まで沸かしたら止めます（いま {lit(pct)}）。"
                            f"昼の{conf['start_hour']}時から余った電気で沸かします（夕方は自動に戻さず、止めたまま）", True)
    state["night_heat"] = None
    err = eco_set(0xB0, b"\x43")
    if err:
        return result(False, f"夜の沸き上げを止められませんでした（{EPC_NAME[0xB0]}：{err}）（10分後にもう一度試します）", True)
    with lock:
        state["night_stop"] = True
        state["plan_method"] = "stop"
    return result(True, f"{name}は晴れの予報：夜の沸き上げを止めました（残り {pct if pct is not None else '?'}%）。"
                        f"昼の{conf['start_hour']}時から余った電気で沸かします（夕方も自動に戻さず止めたまま。毎日の設定で次の夜を決めます）"
                        f"（夜中に残りが{conf.get('safety_pct', 30)}%より減ったら、止めるのをやめて沸かします）", True)


def eco_pause(reason):
    """「夜は止める」のときの沸き増しの終わり：自動に戻さず、止めたままにする（昼の高い電気で沸かさないため）"""
    err = eco_set(0xB0, b"\x43")
    log(f"沸き増しを止めました（{reason}）" if not err else f"沸き増しを止められませんでした（{err}）")
    with lock:
        state["by_us"] = False


counters = {"over": 0, "buy": 0}


def eco_auto(reason):
    if not state["eco"].get("can_manual", True):
        return
    err = eco_set(0xB0, b"\x41")
    log(f"自動の沸き上げに戻しました（{reason}）" if not err else f"自動の沸き上げに戻せませんでした（{err}）")
    with lock:
        state["by_us"] = False


def store_ahead_cost(now=None):
    """翌日分のお湯を、いま（昼の余った電気）で沸かすのと、今夜（安い時間）に買った電気で沸かすのとで、どちらが安いか。
    昼：売れたはずの電気（売電の単価）＋ 夜まで余分に冷める分。夜：その時刻の単価 ÷ その時刻の外気温での効率（COP）。
    戻り値：{"day": 100L あたりの円, "night": 同, "cheaper": 昼のほうが安いか, "how": 説明}"""
    now = now or datetime.now()
    tank = float((state.get("eco") or {}).get("tank") or 460)
    t_tank = tank_temp_eff()[0]
    w0, w1 = night_window(now if now.hour >= 12 else now + timedelta(hours=12))
    t_in = SUPPLY_TEMP[(w1.month - 1) % 12]
    q = 100 * 4.186 * max(10.0, t_tank - t_in) / 3600                      # 100L を沸かす熱（kWh）
    temps = outdoor_temps()
    t_day = temp_at(now, temps)
    night_at = w1 - timedelta(hours=2)                                       # 夜はできるだけ遅く（朝の前）に沸かす
    t_night = temp_at(night_at, temps)
    # 夜まで余分に置いておくあいだに冷める分（タンクの冷め方を、増やした量の割合で）
    k = float(conf.get("tank_loss_w_per_k") or 1.0) / 1000
    hold_h = max(0.0, (night_at - now).total_seconds() / 3600)
    t_avg = (t_day if t_day is not None else 10) - 3
    loss_q = k * max(0.0, t_tank - t_avg) * hold_h * (100 / max(100.0, tank))
    sell = float(conf.get("tariff_sell") or 0)
    rate = rate_at(night_at)
    day = (q + loss_q) / cop_at(t_day if t_day is not None else 15) * sell
    if rate is None:
        return {"day": round(day), "night": None, "cheaper": True,
                "how": "電気料金のプランが無いので比べられません（ふつうは売電より夜の電気が高いので、昼に沸かします）"}
    night = q / cop_at(t_night if t_night is not None else 5) * rate
    cheaper = day < night
    how = (f"100L あたり 昼 約{day:.0f}円（売電 {sell:g}円/kWh・冷める分 込み）／夜 約{night:.0f}円（{night_at:%H}時 {rate:.1f}円/kWh）"
           + ("なので昼が安い" if cheaper else "なので夜が安い"))
    if sell <= 0:
        how += "。売電の単価が入っていないので 0円 として比べています（⚙ 電気料金 で入れられます）"
    return {"day": round(day), "night": round(night), "cheaper": cheaper, "how": how}


def day_store_target(now=None):
    """昼に余った電気で沸かす目標（L）：今夜の沸き上げまでに使う予想＋余裕 ＋ 翌日1日分の予想 ＋ 冷めて減る分。
    翌日分を先に沸かしておけば、夜の沸き上げ（買う電気）がその分減る。予想が無ければ満タン近く（95%）。
    戻り値：(目標 L, 説明)"""
    now = now or datetime.now()
    tank = (state.get("eco") or {}).get("tank") or 0
    full = int(tank * 0.95) if tank else None
    if not conf.get("hot_store_tomorrow", True) or not tank:
        return full, "満タン近くまで"
    ph = int(conf.get("prep_hour", 17))
    ev = evening_need(now.date(), now.hour if now.hour >= ph else None)
    tom = now.date() + timedelta(days=1)
    p = predict_hot(tom, 0, 24)
    if not ev.get("need") or p is None:
        return full, "満タン近くまで（使う量の記録がまだ少ないため）"
    # 電気代で決める：翌日分を昼に沸かすほうが、夜に沸かすより安いときだけ
    try:
        ec = store_ahead_cost(now)
    except Exception as e:
        print("昼と夜の比べでエラー:", e, flush=True)
        ec = {"cheaper": True, "how": ""}
    if not ec["cheaper"]:
        return min(full, int(ev["need"])), f"今夜の分 {ev['need']}L（翌日分は夜に沸かすほうが安い：{ec['how']}）"
    r = learn_draw_ratio()["r"]
    ex = sum(hot_extra_for(tom, part)[0] for part in ("morning", "evening"))
    tom_l = round((max(p["liters"], p.get("p75") or 0) + ex) * r)
    loss = 0
    if conf.get("hot_temp_learn", True):
        # いまから翌日の夕方まで冷める分の半分（使うにつれて減るため）
        loss = round(loss_liters(now, datetime.combine(tom, datetime.min.time()) + timedelta(hours=ph)) * 0.5)
    t = int(ev["need"] + tom_l + loss)
    return min(full, t), f"今夜の分 {ev['need']}L ＋ 翌日分 {tom_l}L" + (f" ＋ 冷める分 {loss}L" if loss else "") + (f"（{ec['how']}）" if ec.get("how") else "")


def eco_start(surplus):
    s = eco_caps["set"]
    if s is None or 0xC0 in s:
        eco_set(0xC0, b"\x41")
    err = eco_set(0xB0, b"\x42")
    if err:
        log(f"沸き増しを始められませんでした（{err}）")
        return False
    log(f"売電 {surplus / 1000:.1f}kW：余った電気で沸き増しを始めました")
    with lock:
        state["by_us"] = True
    return True


def diagnose():
    """エコキュートが何を読めて、何を設定できるかを調べる"""
    ip, eoj = conf["eco_ip"], conf["eco_eoj"]
    if not ip:
        return "エコキュートの IP アドレスが設定されていません"
    lines = [f"【エコキュート（{ip}・{eoj}）】"]
    m = el.get(ip, eoj, [0x9E, 0x9F], timeout=5)
    setm = prop_map(m[0x9E]) if m and 0x9E in m else None
    getm = prop_map(m[0x9F]) if m and 0x9F in m else None
    if setm is not None:
        eco_caps["set"] = setm
    else:
        lines.append("設定できる項目の一覧を読めませんでした" + ("（返事がありません）" if m is None else ""))
    for epc in DIAG_EPCS:
        v = el.get(ip, eoj, [epc], timeout=4)
        val = v.get(epc) if v else None
        txt = val.hex().upper() if val else "読めない"
        if epc == 0xB6 and val:
            txt += f"（{TANK_MODE.get(val[0], '?')}）"
        if epc in (0xE1, 0xE2) and val and len(val) >= 2:
            txt += f"（{int.from_bytes(val[:2], 'big')}L）"
        can = "（不明）" if setm is None else "設定できる" if epc in setm else "設定できない"
        lines.append(f"・{DIAG_NAME.get(epc, hex(epc))}：{can}・値 {txt}")
    lines.append("→ 夜の沸き上げを減らす方法：" + (
        "エネルギーシフト" if setm and 0xC7 in setm and not state.get("shift_unsupported")
        else "タンクの運転モード（晴れの夜だけ「節約」）" if setm is None or 0xB6 in setm
        else "外からは変えられません（エコキュートのアプリ・リモコンの設定を使ってください）"))
    return "\n".join(lines)


def away_tick(eco):
    """留守の間は沸き上げを止める（沸き上げ自動設定 0xB0 = 手動沸き上げ停止）。True のあいだは、ほかの沸き上げの制御をしない"""
    until = float(conf.get("away_until") or 0)
    if not until or not conf.get("eco_ip"):
        return False
    now = time.time()
    reheat = until - float(conf.get("away_reheat_hours") or 0) * 3600
    if now >= until:
        with lock:
            conf["away_until"] = 0
            save_json(CONF_PATH, conf)
        if state.get("away") == "stop":
            eco_set(0xB0, b"\x41")
        state.pop("away", None)
        log("留守が終わりました（ふだんの沸き上げに戻ります）")
        return False
    if now >= reheat:
        if state.get("away") != "reheat":
            err = eco_set(0xB0, b"\x41")
            if not err:
                state["away"] = "reheat"
                log("留守：帰る前なので、沸き上げを自動に戻しました（お湯を沸かします）")
                # 残りが少なければ、すぐに沸き増しする
                pct = remain_pct(eco)
                if pct is not None and pct < 60 and (eco or {}).get("can_manual", True):
                    eco_set(0xB0, b"\x42")
        state["status"] = f"留守：{datetime.fromtimestamp(until).strftime('%m/%d %H:%M')} に帰る予定。お湯を沸かしています"
        return True
    # 止めておく（エコキュートのリモコンで戻されても、10分ごとに止め直す）
    if state.get("away") != "stop" or now - state.get("away_checked", 0) > 600:
        state["away_checked"] = now
        if True:
            err = eco_set(0xB0, b"\x43")
            if not err and state.get("away") != "stop":
                state["away"] = "stop"
                log(f"留守：{datetime.fromtimestamp(until).strftime('%m/%d %H:%M')} まで沸き上げを止めました")
            elif err:
                log(f"留守：沸き上げを止められませんでした（{err}）")
    state["status"] = (f"留守：{datetime.fromtimestamp(until).strftime('%m/%d %H:%M')} まで沸き上げを止めています"
                       f"（{datetime.fromtimestamp(reheat).strftime('%m/%d %H:%M')} から沸かします）")
    state["night_stop"] = False
    state["night_pending"] = False
    return True


def tick():
    now = datetime.now()
    in_window = conf["start_hour"] <= now.hour < conf["end_hour"]
    eco = eco_read() if conf["eco_ip"] else None
    surplus, source = read_surplus()
    state["surplus_from"] = source
    if surplus is not None:
        with lock:
            state["history"].append([time.time(), surplus])
            cut = time.time() - 3600
            state["history"] = [p for p in state["history"] if p[0] >= cut]
            state["surplus_w"] = surplus
    hot_water_track(eco)
    # リモコンやメーカーのアプリで沸き上げの設定が変えられていたら、そちらを優先する
    ov = override_tick(eco, now) if conf["eco_ip"] else None
    # 買電が多いときはお湯を沸かさない（だれが沸かしていても止める）
    if conf["eco_ip"] and ov != "all":
        try:
            h_ = now.hour
            guard_tick(eco, surplus, 15 if conf["enabled"] and conf["start_hour"] <= h_ < conf["end_hour"] else 60)
        except Exception as e:
            print("買電の見張りでエラー:", e, flush=True)
    try:
        selfsuff_tick(surplus)
    except Exception as e:
        print("自給率の見張りでエラー:", e, flush=True)
    if ov == "all":
        state["status"] = f"リモコンなどでの設定を優先しています：{OVERRIDE_TEXT[state['override']['kind']]}"
        return
    # 留守：決めた時刻まで沸き上げを止めておき、帰る前に沸かし始める（おひさま沸き上げがオフでも働く）
    if away_tick(eco):
        state["min_heat"] = None
        return
    # お湯の残りを、決めた量より減らさない
    try:
        if min_hot_tick(eco, now):
            return
    except Exception as e:
        print("お湯の下限の見張りでエラー:", e, flush=True)
    if not conf["enabled"]:
        state["status"] = "おひさま沸き上げはオフです"
        return
    if not conf["eco_ip"]:
        state["status"] = "エコキュートの IP アドレスが設定されていません"
        return

    # 「夜は止める」：目標の量まで沸いたら止める
    pct0 = remain_pct(eco)
    if state.get("night_pending") and not in_window and pct0 is not None and pct0 >= night_target_pct():
        if not eco_set(0xB0, b"\x43"):
            state["night_pending"] = False
            state["night_stop"] = True
            tank = (eco or {}).get("tank")
            log(f"夜の沸き上げを止めました（{pct0}%" + (f"・約{tank * pct0 // 100}L" if tank else "") + " まで沸きました）")

    # 1. 毎日の設定
    plan = state.get("plan") or {}
    target = plan_target().isoformat()
    if ov != "plan" and (now.hour >= conf["plan_hour"] or now.hour < 5) and (plan.get("date") != target or (not plan.get("ok") and time.time() >= retry_at[0])):
        run_plan()
    # 朝 7 時の確認
    today = date.today().isoformat()
    if ov != "plan" and now.hour == 7 and morning_checked[0] != today and conf["shift"]:
        morning_checked[0] = today
        p = state.get("plan") or {}
        if p.get("date") == today and p.get("sunny") is not None and eco and eco.get("shift_raw") is not None and not state.get("shift_unsupported") and conf.get("night_method") != "stop":
            if eco["shift_raw"] == (0x41 if p["sunny"] else 0x42):
                log("朝の確認：昨夜の設定どおりです")
            else:
                log("朝の確認：昨夜の設定が変わっています。設定し直します")
                run_plan()

    # タンクの運転モードを「節約」にしていたら、昼の時間帯が終わったところで「標準」に戻す
    if state.get("tank_by_us") and now.hour >= conf["end_hour"] and now.hour < conf["plan_hour"]:
        err = eco_set(0xB6, b"\x41")
        if not err:
            state["tank_by_us"] = False
            log("昼の時間帯が終わったので、タンクの運転モードを「標準」に戻しました")

    # 「夜は止める」：夜中にお湯が減りすぎたら、止めるのをやめる（安い夜の電気で沸かす）
    pct = remain_pct(eco)
    if state.get("night_stop") and conf.get("safety_hour", 4) <= now.hour < conf["start_hour"] and pct is not None and pct < conf.get("safety_pct", 30):
        if not eco_set(0xB0, b"\x41"):
            state["night_stop"] = False
            log(f"残りのお湯が少ない（{pct}%）ため、夜の沸き上げを止めるのをやめました（自動に戻しました）")
    # 夜の沸き上げ（できるだけ遅く）
    try:
        night_heat_tick(eco, now)
    except Exception as e:
        print("夜の沸き上げでエラー:", e, flush=True)
    # 「夜は止める」：昼の時間帯が終わっても自動には戻さない（夕方に高い電気で沸かさないため）。
    # 毎日の設定で「今夜は沸かす」と決めたときや、毎日の設定ができていないときは、夜の沸き上げの時刻に自動へ戻す
    at_night = now.hour >= night_start_h() or now.hour < conf["start_hour"]
    tonight = (now.date() if now.hour < 12 else now.date() + timedelta(days=1)).isoformat()  # 今夜の毎日の設定の対象（翌日）
    plan_ok = (state.get("plan") or {}).get("date") == tonight and (state.get("plan") or {}).get("ok")
    if state.get("night_stop") and at_night and not state.get("night_heat") and (state.get("night_resume") or not plan_ok):
        if not eco_set(0xB0, b"\x41"):
            state["night_stop"] = False
            state["night_resume"] = False
            state["by_us"] = False
            log("夜の沸き上げの時刻になったので、沸き上げを自動に戻しました" + ("" if plan_ok else "（毎日の設定ができていないため）"))
    elif state.get("night_resume") and not state.get("night_stop"):
        state["night_resume"] = False
    # 「夜は止める」：昼の時間帯の終わる2時間前に、まだお湯が少なければ、売電が無くても沸かす（お湯切れを防ぐ保険）
    if not conf.get("hot_auto") and state.get("night_stop") and in_window and now.hour >= conf["end_hour"] - 2 and not state["by_us"] \
            and pct is not None and pct < conf.get("ensure_pct", 60) and not (eco or {}).get("heating"):
        if not eco_set(0xB0, b"\x42"):
            state["by_us"] = True
            state["ensure"] = True
            log(f"残りのお湯が少ない（{pct}%）ため、売電が無くても沸き増しを始めました（お湯切れを防ぐため）")

    # 夕方の準備（過去の使用量から）。お湯切れを防ぐための沸き上げなので、買電が多くて一時停止しているあいだも見張る
    # （足りなければ、一時停止をやめて沸かす）
    try:
        prep_tick(eco, now)
    except Exception as e:
        print("夕方の準備でエラー:", e, flush=True)
    # 買電が多くて一時停止しているあいだは、昼の沸き増しを始めない
    if guard["active"]:
        state["status"] = f"買電が多いので沸き上げを一時停止しています（{guard['reason']}）"
        return
    prep_on = bool((state.get("prep") or {}).get("heating"))

    # 2. 昼：売電をリアルタイムに見て沸き増し
    if not in_window:
        counters["over"] = counters["buy"] = 0
        if prep_on:
            p_ = state["prep"]
            state["status"] = f"夕方の準備：{conf.get('prep_hour', 17)}時までに {p_.get('need')}L になるよう沸かしています"
            return
        state["ensure"] = False
        if state["by_us"]:
            eco_auto("昼の時間帯が終わったため")
        state["status"] = f"待機中（{conf['start_hour']}時〜{conf['end_hour']}時に、余った電気で沸かします）"
        return
    if not conf["meter_ip"] and not conf.get("aiseg_url"):
        state["status"] = "売電を読む機器（AiSEG2 またはスマートメーター）が設定されていません（昼の沸き増しは行いません）"
        return
    if surplus is None:
        state["status"] = state.get("aiseg_error") or f"スマートメーター（{conf['meter_ip']}）から返事がありません"
        return
    # 昼に沸かす目標：今夜の分＋翌日分（翌日分を先に沸かしておく）。目標に届いたら止める
    try:
        day_t, day_how = day_store_target(now)
    except Exception as e:
        print("昼の沸き上げの目標でエラー:", e, flush=True)
        day_t, day_how = (int(eco["tank"] * 0.95) if eco and eco.get("tank") else None), "満タン近くまで"
    state["day_store"] = {"target": day_t, "how": day_how}
    full = bool(eco and eco.get("remain") is not None and day_t and eco["remain"] >= day_t)
    th = conf["threshold_w"]
    if not state["by_us"]:
        counters["over"] = counters["over"] + 15 if surplus >= th else 0
        state["status"] = f"昼の時間帯：売電 {max(0, surplus) / 1000:.1f}kW（{th / 1000:.1f}kW 以上が2分続くと沸き増し）"
        if counters["over"] >= 120 and not (eco or {}).get("heating") and not full and (eco or {}).get("can_manual", True):
            if eco_start(surplus):
                counters["buy"] = 0
    else:
        counters["buy"] = counters["buy"] + 15 if surplus < -conf["stop_buy_w"] else 0
        state["status"] = "余った電気で沸き増し中（" + (f"売電 {surplus / 1000:.1f}kW" if surplus >= 0 else f"買電 {-surplus / 1000:.1f}kW") + "）"
        stop = eco_pause if state.get("night_stop") else eco_auto
        if full:
            stop(f"今夜の分と翌日分（{day_t}L：{day_how}）まで沸いたため" if conf.get("hot_store_tomorrow", True) else "お湯がいっぱいになったため")
            state["ensure"] = False
        elif eco and not eco.get("heating") and surplus >= 0 and eco.get("can_manual", True) and time.time() - state.get("day_resent", 0) > 600:
            # エコキュートが自分の決めた量で沸き増しを終えたが、まだ目標に届かず電気も余っている：もう一度沸き増し
            state["day_resent"] = time.time()
            if not eco_set(0xB0, b"\x42"):
                log(f"まだ電気が余っているので、沸き増しを続けます（いま {eco.get('remain')}L・目標 {day_t}L：{day_how}）")
        elif counters["buy"] >= 180 and not state.get("ensure"):
            stop("電気を買い始めたため")


wake = threading.Event()


def loop():
    while True:
        try:
            tick()
        except Exception as e:
            state["status"] = f"エラー：{e}"
        h = datetime.now().hour
        fast = conf["enabled"] and conf["start_hour"] <= h < conf["end_hour"]
        wake.wait(15 if fast else 60)
        wake.clear()


# ================= 画面からの操作（/solar-api/） =================

def cost_summary_safe():
    try:
        return cost_summary()
    except Exception as e:
        print("料金の計算でエラー:", e, flush=True)
        return None


GROUP_DOMAINS = ("switch", "light", "fan", "input_boolean", "climate", "media_player", "cover", "humidifier")


# 「すべての照明」のように、種類で選べるもの（スイッチは、冷蔵庫などのコンセントも入ってしまうので選べない）
GROUP_KINDS = ("light", "climate", "cover", "fan", "media_player")


def clean_groups(v, old=None):
    """old：いまの設定。種類（kind）を知らない古い版のアプリが保存し直しても、種類の設定が消えないようにする"""
    prev = {g.get("id"): g for g in old or [] if isinstance(g, dict)}
    if not isinstance(v, list) or len(v) > 30:
        return None
    out = []
    for g in v:
        if not isinstance(g, dict):
            return None
        ents = [str(e) for e in g.get("entities") or []]
        if len(ents) > 60 or not all(re.fullmatch(r"[a-z_]+\.[a-z0-9_]+", e) and e.split(".")[0] in GROUP_DOMAINS for e in ents):
            return None
        act = g.get("action") if g.get("action") in ("on", "off", "toggle") else "off"
        o = {"id": str(g.get("id") or uuid.uuid4().hex[:8])[:16], "name": str(g.get("name") or "まとめて")[:30],
             "icon": str(g.get("icon") or "")[:4], "action": act, "entities": ents}
        src = g if "kind" in g else prev.get(g.get("id")) or {}
        if src.get("kind"):
            exc = [str(e) for e in src.get("exclude") or []]
            if src["kind"] not in GROUP_KINDS or len(exc) > 200 or not all(re.fullmatch(r"[a-z_]+\.[a-z0-9_]+", e) for e in exc):
                return None
            o.update(kind=src["kind"], exclude=exc, entities=[])
        out.append(o)
    return out


def group_members(g, states=None):
    """ボタンの対象の機器。種類で選んだボタンは、押したときにある機器から決める（あとから増えた機器も入る）。
    つながっていない機器と、Home Assistant のグループ（中の機器を直接操作するので）は除く"""
    kind = g.get("kind")
    if not kind:
        return list(g.get("entities") or [])
    states = ha_req("GET", "/api/states") if states is None else states
    exc = set(g.get("exclude") or [])
    out = [s["entity_id"] for s in states or [] if s.get("entity_id", "").startswith(kind + ".") and s["entity_id"] not in exc
           and s.get("state") != "unavailable" and not isinstance((s.get("attributes") or {}).get("entity_id"), list)]
    out += [d["id"] for d in conf.get("el_devices") or [] if str(d.get("id", "")).startswith(kind + ".") and d["id"] not in exc and d["id"] not in out]
    return out


def run_group(g, action):
    """ボタン1つで、いくつもの機器をまとめてつける・消す（同時に送る）"""
    states = None
    if g.get("kind") or action == "toggle":
        states = ha_req("GET", "/api/states")
    ents = group_members(g, states)
    if action == "toggle":
        # 1台でもついていれば全部消し、全部消えていればつける
        st = {s.get("entity_id"): s.get("state") for s in states or []}
        action = "off" if any(st.get(e) not in (None, "off", "closed", "unavailable", "unknown", "standby") for e in ents) else "on"
    if action not in ("on", "off"):
        action = "off"
    res = {}

    def one(eid):
        try:
            dom = eid.split(".")[0]
            if is_el_entity(eid):
                el_call(eid, "close_cover" if dom == "cover" and action == "off" else "open_cover" if dom == "cover" else "turn_" + action)
            elif dom == "cover":
                ha_call("cover", "open_cover" if action == "on" else "close_cover", {"entity_id": eid})
            else:
                ha_call("homeassistant", "turn_" + action, {"entity_id": eid})
            res[eid] = "ok"
        except Exception as e:
            res[eid] = str(e)[:80]
    th = [threading.Thread(target=one, args=(e,), daemon=True) for e in ents]
    for t in th:
        t.start()
    for t in th:
        t.join(15)
    ng = [e for e in ents if res.get(e) != "ok"]
    log(f"まとめて操作「{g.get('name')}」：{len(res) - len(ng)}台を{'つけ' if action == 'on' else '消し'}ました" + (f"（できなかった：{len(ng)}台）" if ng else ""))
    return {"ok": not ng, "done": len(res) - len(ng), "failed": ng, "results": res, "action": action}


def server_setup_info():
    """サーバーのセットアップの版と、自動で実行し直した最後の結果（画面に出す）"""
    out = {}
    try:
        with open("/etc/homepanel/setup_version", encoding="utf-8") as f:
            out["version"] = int(f.read().strip() or 0)
    except Exception:
        out["version"] = None
    try:
        p_ = "/var/lib/homepanel-setup/last.log"
        out["auto_at"] = os.path.getmtime(p_)
        with open(p_, encoding="utf-8", errors="replace") as f:
            tail = f.read()[-2000:].strip().splitlines()
        out["auto_ok"] = bool(tail) and tail[-1].strip() == "終了コード 0"
        out["auto_last"] = tail[-1][:200] if tail else ""
    except Exception:
        pass
    return out


def hot_plan_safe():
    try:
        return hot_plan_public()
    except Exception as e:
        return {"error": str(e)}


def circuits_now_safe():
    try:
        return circuits_now()
    except Exception:
        return []


def live_state():
    """いまの発電・消費・売買電とエコキュートの様子（画面のリアルタイム表示用）。古ければ AiSEG2 から読み直す"""
    p = state.get("power") or {}
    if conf.get("aiseg_url") and time.time() - state.get("power_at", 0) > 8:
        try:
            if aiseg_surplus_w() is not None:
                state["power_at"] = time.time()
                p = state.get("power") or {}
        except Exception:
            pass
    eco = state.get("eco") or {}
    today = (energy.get("days", {}).get(date.today().isoformat()) or {})
    return {"at": state.get("power_at") or time.time(), "generation_w": p.get("generation_w"), "consumption_w": p.get("consumption_w"),
            "surplus_w": (p.get("generation_w") or 0) - (p.get("consumption_w") or 0) if p.get("consumption_w") is not None else state.get("surplus_w"),
            "eco": {k: eco.get(k) for k in ("online", "heating", "manual", "remain", "tank")},
            "eco_today_kwh": (today.get("circuits_kwh") or {}).get("エコキュート"),
            "away_until": conf.get("away_until") or 0, "away": state.get("away"),
            "demand": demand_state.get("last"), "demand_alert": state.get("demand_alert"), "heat_guard": guard_public(),
            "circuits": circuits_now_safe(), "selfsuff": selfsuff_public(), "auto_now": auto_now()}


def public_state():
    with lock:
        c = {k: v for k, v in conf.items() if k not in SECRET_CONF and k != "el_shared"}
        c["el_shared_at"] = (conf.get("el_shared") or {}).get("at") or 0
        c["aiseg_password_set"] = bool(conf.get("aiseg_password"))
        c["ha_token_set"] = bool(conf.get("ha_token"))
        hot = [p for p in energy.get("hot", []) if p[0] > time.time() - 86400]
        return {"night_pending": bool(state.get("night_pending")), "daily": dict(sorted(energy.get("days", {}).items())[-10:]),
                "hot_history": hot, "hot_hourly": state.get("hot_hourly"), "cost": cost_summary_safe(), "forecast": state.get("forecast"),
                "away_until": conf.get("away_until") or 0, "away": state.get("away"), "demand": demand_state.get("last"),
                "hot_plan": hot_plan_safe(), "bath": {k: v for k, v in (state.get("bath") or {}).items() if k != "samples"}, "heat_guard": guard_public(), "override": override_public(), "selfsuff": selfsuff_public(), "auto_now": auto_now(),
                "run_alert_now": {k: v for k, v in run_alert_state["last"].items()},
                "aiseg_ha": {"count": len(aiseg_ha_state["sent"]), "error": aiseg_ha_state["error"], "at": aiseg_ha_state["at"] or None},
                "heat_temp": {"value": heat_temp_state.get("value"), "at": heat_temp_state.get("at") or None, "error": heat_temp_state.get("error"),
                              "used": tank_temp_eff()[0], "used_how": tank_temp_eff()[1]},
                "el_rescue": {"on": bool(conf.get("el_rescue", True)), "targets": el_rescue_targets(), "sent": el_rescue_state["sent"],
                              "every_min": float(conf.get("el_rescue_min") or 3),
                              "repeat": int(conf.get("el_rescue_repeat") or 1), "all": bool(conf.get("el_rescue_all")),
                              "at": el_rescue_state["last"] or None, "error": el_rescue_state["error"]},
                "remote": remote_public(),
                "server_setup": server_setup_info(),
                "aiseg_daily": {"ok": aiseg_daily["ok"], "pages": aiseg_daily["pages"]},
                "night_stop": bool(state.get("night_stop")), "power": state.get("power"), "surplus_from": state.get("surplus_from"), "aiseg_error": state.get("aiseg_error"), "config": c, "plan": state.get("plan"), "shift_unsupported": bool(state.get("shift_unsupported")), "log": state["log"][:40], "status": state["status"],
                "surplus_w": state.get("surplus_w") if state["history"] and time.time() - state["history"][-1][0] < 120 else None,
                "history": state["history"], "eco": state["eco"], "by_us": state["by_us"], "server_time": time.time()}



# ================= 画面からの操作の確認（Home Assistant にログインしている人だけ） =================
# 家の中のネットワークの、ほかの機器（来客のスマートフォン・家電など）から勝手に操作されないように、
# 画面（アプリ・iPad）が送ってくる Home Assistant のアクセストークンを、Home Assistant に問い合わせて確かめる。
HA_BASE_ENV = os.environ.get("HOMEPANEL_HA_URL", "").rstrip("/")
_auth_cache = {}


def ha_base_url():
    return HA_BASE_ENV or str(conf.get("ha_url") or "").rstrip("/")


# 認証の結果を覚えておく時間（秒）。一般の操作は2分、管理の操作は1分（Home Assistant でトークンを消したら、すぐ使えなくするため）
AUTH_TTL_USER = 120
AUTH_TTL_ADMIN = 60
_admin_cache = {}


def _ha_get_status(path, tok):
    """Home Assistant に path を GET して、HTTP の状態コードを返す（読めなければ 0）。本文は読まない"""
    try:
        req = urllib.request.Request(ha_base_url() + path, headers={"Authorization": "Bearer " + tok})
        with urllib.request.urlopen(req, timeout=6) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except Exception:
        return 0


def _cache_put(cache, k):
    if len(cache) >= 100:
        # 古いものから消す
        for old in sorted(cache, key=cache.get)[:50]:
            cache.pop(old, None)
    cache[k] = time.time()


def check_ha_token(tok, admin=False):
    """Home Assistant のアクセストークンが使えるか（admin=True なら、Home Assistant の管理者のものか）を確かめる。
    使えるかは /api/ が 200 を返すか、管理者かは管理者だけが読める /api/error_log が 200 を返すか、WebSocket の is_admin で決める"""
    import hashlib
    if not tok or len(tok) > 4096 or not ha_base_url():
        return False
    k = hashlib.sha256(tok.encode()).hexdigest()
    t = _auth_cache.get(k)
    if not (t and time.time() - t < AUTH_TTL_USER):
        if _ha_get_status("/api/", tok) != 200:
            _auth_cache.pop(k, None)
            _admin_cache.pop(k, None)
            return False
        _cache_put(_auth_cache, k)
    if not admin:
        return True
    t = _admin_cache.get(k)
    if t and time.time() - t < AUTH_TTL_ADMIN:
        return True
    if _ha_get_status("/api/error_log", tok) == 200 or ha_token_is_admin(tok):
        _cache_put(_admin_cache, k)
        return True
    return False


def ha_token_is_admin(tok):
    """そのトークンの人が Home Assistant の管理者か（WebSocket の auth/current_user の is_admin）。
    Home Assistant OS ではログのファイルを作らない設定のことがあり、/api/error_log では確かめられないため"""
    try:
        r = ha_ws_request([{"type": "auth/current_user"}], timeout=8, token=tok)[0] or {}
        return r.get("is_admin") is True
    except Exception as e:
        print("管理者かどうかを確かめられませんでした:", e, flush=True)
        return False


# このサーバーの中での作業（コンソールでの確認など）用のトークン。root と このサービスだけが読める（0600）
LOCAL_TOKEN_PATH = os.path.join(DIR, "local_token")


def local_token():
    try:
        with open(LOCAL_TOKEN_PATH, encoding="utf-8") as f:
            v = f.read().strip()
        if len(v) >= 32:
            return v
    except Exception:
        pass
    import secrets
    v = secrets.token_urlsafe(32)
    os.makedirs(DIR, exist_ok=True)
    fd = os.open(LOCAL_TOKEN_PATH + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(v)
    os.replace(LOCAL_TOKEN_PATH + ".tmp", LOCAL_TOKEN_PATH)
    return v


def bearer(handler):
    """Authorization: Bearer のトークン。URL のクエリのトークンは受け付けない（履歴・記録に残るため）"""
    h = handler.headers.get("Authorization") or ""
    return h[7:].strip() if h.lower().startswith("bearer ") else ""


def request_authorized(handler, admin=False):
    """全部の窓口で認証が要る（転送のヘッダーの有無では決めない）。
    使えるのは、Home Assistant のアクセストークン（admin=True のときは管理者のもの）か、このサーバーの中だけで読めるローカルのトークン"""
    import hmac
    tok = bearer(handler)
    if not tok:
        return False
    if hmac.compare_digest(tok.encode(), local_token().encode()):
        return True
    return check_ha_token(tok, admin)


class BodyError(Exception):
    def __init__(self, code, msg):
        super().__init__(msg)
        self.code = code
        self.msg = msg


# 変えるのに Home Assistant の管理者の権限が要る設定（接続先・パスワード・鍵・操作する機器のアドレス）
ADMIN_KEYS = {"eco_ip", "eco_eoj", "meter_ip", "meter_eoj", "aiseg_url", "aiseg_user", "aiseg_password", "ha_url", "ha_token", "power_devices"}
# 管理者だけが使える窓口（AiSEG2・機器の調べ物）
ADMIN_PATHS = {"/aiseg-test", "/aiseg-circuits", "/aiseg-probe", "/aiseg-flow-probe", "/aiseg-raw", "/discover", "/diagnose",
               "/invite", "/invite/list", "/invite/revoke"}


# ================= 家族にアプリを配る（招待コード） =================
# 管理者がアプリで招待コードを作る → 家族が家の Wi-Fi で http://このサーバー/install を開き、コードを入れて Android 版を入れる。
# コードはそのときだけ見せ、サーバーには SHA-256 だけを残す。期限と回数つき。間違いが続く端末は15分止める。
INVITES_PATH = os.path.join(DIR, "invites.json")
APK_PATH = os.environ.get("HOMEPANEL_APK", "/srv/homepanel-android/HomePanel.apk")
APK_INFO_PATH = os.path.join(os.path.dirname(APK_PATH), "latest.json")
INVITE_ALPHA = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"   # 見まちがえやすい 0/O・1/I は使わない
invites = {"list": []}
invite_fail = {}   # IP → [失敗の時刻]


def load_invites():
    try:
        with open(INVITES_PATH) as fp:
            d = json.load(fp)
        if isinstance(d, dict) and isinstance(d.get("list"), list):
            invites["list"] = d["list"]
    except (OSError, ValueError):
        pass


def _code_hash(code):
    return hashlib.sha256(("homepanel-invite:" + code).encode()).hexdigest()


def norm_code(code):
    return re.sub(r"[\s\-]", "", str(code or "")).upper()[:32]


def create_invite(hours=24, uses=3, label="", by="", now=None):
    now = now or time.time()
    hours = int(hours) if isinstance(hours, (int, float)) and not isinstance(hours, bool) else 0
    uses = int(uses) if isinstance(uses, (int, float)) and not isinstance(uses, bool) else 0
    if not 1 <= hours <= 24 * 7:
        raise ValueError("有効な時間は 1時間〜7日 で選んでください")
    if not 1 <= uses <= 10:
        raise ValueError("使える回数は 1〜10回 で選んでください")
    label = re.sub(r"[\x00-\x1f]", "", str(label or ""))[:30]
    code = "".join(secrets.choice(INVITE_ALPHA) for _ in range(8))
    inv = {"id": secrets.token_hex(4), "hash": _code_hash(code), "label": label, "by": str(by)[:40],
           "created": int(now), "expires": int(now + hours * 3600), "uses_left": uses, "uses": uses, "used": []}
    with lock:
        lst = [x for x in invites["list"] if x.get("expires", 0) > now - 30 * 86400][-49:]
        lst.append(inv)
        invites["list"] = lst
        save_json(INVITES_PATH, invites)
    return code, inv


def invite_public(now=None):
    now = now or time.time()
    out = []
    with lock:
        for x in reversed(invites["list"]):
            st = "revoked" if x.get("revoked") else "expired" if x["expires"] <= now else "used_up" if x["uses_left"] <= 0 else "active"
            out.append({k: x.get(k) for k in ("id", "label", "by", "created", "expires", "uses_left", "uses", "used")} | {"status": st})
    return out


def revoke_invite(iid):
    with lock:
        for x in invites["list"]:
            if x.get("id") == iid:
                x["revoked"] = int(time.time())
                save_json(INVITES_PATH, invites)
                return True
    return False


def check_invite(code, ip, consume=False, ua="", now=None):
    """コードが使えれば招待の dict、使えなければ (None, 理由)。consume なら回数を1つ使う"""
    now = now or time.time()
    fails = [t for t in invite_fail.get(ip, []) if now - t < 900]
    invite_fail[ip] = fails
    if len(fails) >= 8:
        return None, "コードの間違いが続いたため、15分たってからもう一度試してください"
    code = norm_code(code)
    h = _code_hash(code) if code else ""
    with lock:
        inv = next((x for x in invites["list"] if code and secrets.compare_digest(x.get("hash", ""), h)), None)
        if not inv:
            fails.append(now)
            return None, "コードがちがいます（大文字・小文字は区別しません）"
        if inv.get("revoked"):
            return None, "このコードは取り消されています。家の管理者に新しいコードをもらってください"
        if inv["expires"] <= now:
            return None, "このコードは期限が切れています。家の管理者に新しいコードをもらってください"
        if inv["uses_left"] <= 0:
            return None, "このコードはもう使い切りました。家の管理者に新しいコードをもらってください"
        if consume:
            inv["uses_left"] -= 1
            inv["used"] = (inv.get("used") or [])[-9:] + [{"at": int(now), "ip": ip, "ua": str(ua)[:80]}]
            save_json(INVITES_PATH, invites)
        return dict(inv), None


def _install_page(host, code="", err=None, ok=False):
    e = html.escape
    try:
        with open(APK_INFO_PATH) as fp:
            info = json.load(fp)
    except (OSError, ValueError):
        info = {}
    ha = str(conf.get("ha_url") or "").rstrip("/")
    q = urllib.parse.quote(code)
    host = e(host)
    body = f"""<h1>🏠 ホームパネルを入れる</h1>
<p>家の Wi-Fi につないだ端末で開いてください。家の外からは使えません。</p>"""
    if not ok:
        body += f"""<form method="get" action="">
<label>家の管理者にもらった招待コード<br><input name="c" value="{e(code)}" autocomplete="off" autocapitalize="characters" inputmode="text" maxlength="12" required autofocus></label>
<button type="submit">次へ</button></form>""" + (f'<p class="err">{e(err)}</p>' if err else "")
    else:
        ver = e(str(info.get("tag") or ""))
        body += f"""<p class="ok">✓ コードを確かめました</p>
<h2>Android（Fire タブレット・スマートフォン）</h2>
<ol>
<li><a class="btn" href="install/apk?c={q}">アプリをダウンロード{(" " + ver) if ver else ""}</a><br><small>このボタンを押すと、コードの回数を1回使います</small></li>
<li>ダウンロードしたファイルを開き「インストール」。初めてのときは「提供元不明のアプリ」（この提供元を許可）をオンにして戻ります。</li>
<li>アプリを開き、Home Assistant のアドレス <b>{e(ha) if ha else "（家の管理者に聞いてください）"}</b> と、自分の Home Assistant のユーザー名・パスワードでログインします。</li>
<li>このあとの更新は、アプリの「更新する」ボタンで自動です。</li>
</ol>
<h2>iPad・iPhone</h2>
<ol>
<li>Safari で <a href="http://{host}/ca.crt">証明書</a> を開き「許可」→「設定」アプリでプロファイルをインストール →「一般 → 情報 → 証明書信頼設定」でオン。</li>
<li>Safari で <a href="https://{host}/">https://{host}/</a> を開き、Home Assistant でログイン。</li>
<li>共有ボタン →「ホーム画面に追加」。</li>
</ol>
<p><small>ログインには、家の管理者が Home Assistant で作った、その人のユーザーを使います（パスワードはアプリに保存しません）。</small></p>"""
    return f"""<!doctype html><html lang="ja"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="referrer" content="no-referrer"><title>ホームパネルを入れる</title>
<style>body{{font-family:system-ui,sans-serif;max-width:640px;margin:0 auto;padding:16px;line-height:1.6;background:#fafafa;color:#222}}
@media (prefers-color-scheme:dark){{body{{background:#121212;color:#eee}}a{{color:#8ab4f8}}}}
input{{font-size:22px;letter-spacing:3px;padding:10px;width:100%;max-width:280px;box-sizing:border-box;text-transform:uppercase}}
button,.btn{{display:inline-block;font-size:18px;padding:12px 20px;margin-top:10px;border-radius:10px;border:0;background:#1976d2;color:#fff;text-decoration:none}}
.err{{color:#e53935}}.ok{{color:#43a047;font-weight:bold}}li{{margin:8px 0}}</style></head><body>{body}</body></html>"""


def client_ip_of(h):
    ip = h.client_address[0]
    if ip in ("127.0.0.1", "::1"):
        f = (h.headers.get("X-Forwarded-For") or "").split(",")[-1].strip()
        if f:
            ip = f
    return ip


def serve_install(h, p):
    """招待コードで Android 版を配るページ（ログインなし。家の中のネットワークからだけ）。扱えば True"""
    if p not in ("/install", "/install/apk"):
        return False
    ip = client_ip_of(h)
    try:
        if not ipaddress.ip_address(ip).is_private:
            h._ok({"error": "家の中のネットワークからだけ使えます"}, 403)
            return True
    except ValueError:
        h._ok({"error": "家の中のネットワークからだけ使えます"}, 403)
        return True
    q = urllib.parse.parse_qs(urllib.parse.urlparse(h.path).query)
    code = (q.get("c") or [""])[0]
    host = h.headers.get("X-Forwarded-Host") or h.headers.get("Host") or ""
    host = host if re.fullmatch(r"[A-Za-z0-9.\-]+(:\d+)?", host) else "192.168.1.46"
    if p == "/install":
        inv, err = check_invite(code, ip) if code else (None, None)
        data = _install_page(host, norm_code(code), err, ok=inv is not None).encode()
        h.send_response(200)
        h.send_header("Content-Type", "text/html; charset=utf-8")
        h.send_header("Cache-Control", "no-store")
        h.send_header("Referrer-Policy", "no-referrer")
        h.send_header("X-Content-Type-Options", "nosniff")
        h.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'")
        h.end_headers()
        h.wfile.write(data)
        return True
    if not os.path.exists(APK_PATH):
        h._ok({"error": "サーバーにまだ Android 版がありません（数分たってからもう一度）"}, 503)
        return True
    inv, err = check_invite(code, ip, consume=True, ua=h.headers.get("User-Agent", ""))
    if not inv:
        h._ok({"error": err}, 403)
        return True
    log(f"招待コード（{inv.get('label') or inv['id']}）で Android 版をダウンロードしました（{ip}）")
    size = os.path.getsize(APK_PATH)
    h.send_response(200)
    h.send_header("Content-Type", "application/vnd.android.package-archive")
    h.send_header("Content-Disposition", 'attachment; filename="HomePanel.apk"')
    h.send_header("Content-Length", str(size))
    h.send_header("Cache-Control", "no-store")
    h.end_headers()
    with open(APK_PATH, "rb") as fp:
        while True:
            chunk = fp.read(65536)
            if not chunk:
                break
            h.wfile.write(chunk)
    return True


def needs_admin(p, b):
    if p in ADMIN_PATHS:
        return True
    if p == "/config":
        # 同じ値をそのまま送ってくる（アプリが設定をまとめて送る）だけなら、一般の人でもよい
        for k in ADMIN_KEYS & set(b):
            if k in ("aiseg_password", "ha_token"):
                if b[k]:
                    return True
            elif b[k] != conf.get(k):
                return True
    return False


class Api(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _ok(self, body, code=200):
        data = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    # 1回のリクエストで受け付ける大きさ（設定の JSON は数十KB まで）と、読み取りの待ち時間
    MAX_BODY = 256 * 1024
    timeout = 20

    def _body(self):
        """POST の本文（JSON のオブジェクト）。大きすぎる・形が違うときは BodyError"""
        raw = self.headers.get("Content-Length")
        try:
            n = int(raw or 0)
        except ValueError:
            raise BodyError(400, "Content-Length が正しくありません")
        if n < 0:
            raise BodyError(400, "Content-Length が正しくありません")
        if n > self.MAX_BODY:
            raise BodyError(413, "送られてきたデータが大きすぎます")
        if not n:
            return {}
        try:
            b = json.loads(self.rfile.read(n))
        except Exception:
            raise BodyError(400, "JSON を読めません")
        if not isinstance(b, dict):
            raise BodyError(400, "JSON のオブジェクトを送ってください")
        return b

    def _path(self):
        return urllib.parse.urlparse(self.path).path.replace("/solar-api", "", 1).rstrip("/") or "/"

    def do_GET(self):
        # 家族にアプリを配るページ（招待コードで確かめる。ログインなし）
        if serve_install(self, self._path()):
            return
        if not request_authorized(self):
            return self._ok({"error": "Home Assistant にログインしているアプリ・画面からだけ使えます"}, 401)
        p = self._path()
        if p in ("/", "/status"):
            return self._ok(public_state())
        if p == "/climate":
            return self._ok(climate_public())
        if p == "/timers":
            return self._ok(timers_public())
        if p == "/auth-check":
            # Caddy の forward_auth から：Android のアプリの配布（/android/）を、Home Assistant にログインしたアプリにだけ渡す
            return self._ok({"ok": True})
        if p == "/live":
            return self._ok(live_state())
        if p == "/demand":
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            return self._ok(demand_report((q.get("date") or [date.today().isoformat()])[0]))
        if p == "/notify-services":
            return self._ok({"services": ha_notify_services()})
        if p == "/tariffs":
            return self._ok(tariff_list())
        if p == "/el-shared":
            return self._ok(conf.get("el_shared") or {})
        if p == "/cost-months":
            return self._ok(cost_months())
        if p == "/precond":
            return self._ok(precond_public())
        if p == "/energy5":
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            return self._ok(energy5_report((q.get("date") or [date.today().isoformat()])[0]))
        if p == "/energy":
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            return self._ok(energy_report((q.get("days") or ["7"])[0]))
        self._ok({"error": "not found"}, 404)

    def do_POST(self):
        if not request_authorized(self):
            return self._ok({"error": "Home Assistant にログインしているアプリ・画面からだけ使えます"}, 401)
        p = self._path()
        try:
            b = self._body()
        except BodyError as e:
            return self._ok({"error": e.msg}, e.code)
        if needs_admin(p, b) and not request_authorized(self, admin=True):
            return self._ok({"error": "この設定・操作は Home Assistant の管理者だけができます"}, 403)
        if p == "/config":
            # Home Assistant のアドレスは画面からは変えない（変えられると、鍵（トークン）をほかの場所に送らされてしまうため）
            allowed = set(DEFAULT_CONF) - ({"ha_url"} if HA_BASE_ENV else set())
            with lock:
                # AiSEG2 のアドレスを変えるときは、パスワードも入れ直してもらう（前のパスワードをほかの機器に送らないため）
                if "aiseg_url" in b and str(b["aiseg_url"]).strip() != str(conf.get("aiseg_url") or "").strip() and "aiseg_password" not in b:
                    conf["aiseg_password"] = ""
                if "ha_url" in b and "ha_url" in allowed and str(b["ha_url"]).rstrip("/") != str(conf.get("ha_url") or "").rstrip("/") and "ha_token" not in b:
                    conf["ha_token"] = ""
                for r in b.get("climate_rules") or [] if isinstance(b.get("climate_rules"), list) else []:
                    if not str(r.get("entity", "")).startswith("climate.") or (r.get("source") and not str(r["source"]).startswith("sensor.")):
                        return self._ok({"error": "温度調整の設定が正しくありません"}, 400)
                if "groups" in b:
                    g = clean_groups(b["groups"], conf.get("groups"))
                    if g is None:
                        return self._ok({"error": "まとめて操作の設定が正しくありません"}, 400)
                    b["groups"] = g
                if "hot_extra" in b:
                    ex = b["hot_extra"]
                    if not isinstance(ex, list) or len(ex) > 60 or not all(isinstance(x, dict) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(x.get("date", ""))) for x in ex):
                        return self._ok({"error": "多めの日の設定が正しくありません"}, 400)
                    b["hot_extra"] = [{"date": x["date"], "liters": max(0, min(500, int(x.get("liters") or 0))),
                                       "part": "morning" if x.get("part") == "morning" else "evening", "note": str(x.get("note") or "")[:30]}
                                      for x in ex if x["date"] >= (date.today() - timedelta(days=1)).isoformat()]
                if "hot_margin_l" in b:
                    b["hot_margin_l"] = max(0, min(500, int(float(b["hot_margin_l"] or 0))))
                if "hot_min_l" in b:
                    v = b["hot_min_l"]
                    if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 <= v <= 300:
                        return self._ok({"error": "お湯の下限は 0〜300L で選んでください"}, 400)
                    b["hot_min_l"] = int(v)
                if "start_hour" in b:
                    b["start_hour"] = max(6, min(14, int(b["start_hour"])))
                if "el_devices" in b:
                    ed = b["el_devices"]
                    if not isinstance(ed, list) or len(ed) > 100 or not all(isinstance(x, dict) and is_el_entity(x.get("id")) for x in ed):
                        return self._ok({"error": "ECHONET Lite の機器の一覧が正しくありません"}, 400)
                    b["el_devices"] = [{"id": x["id"], "name": str(x.get("name") or "")[:40], "room": str(x.get("room") or "")[:20]} for x in ed]
                if "remote_devices" in b:
                    v = clean_remote_devices(b["remote_devices"])
                    if v is None:
                        return self._ok({"error": "外出先から操作する機器の選び方が正しくありません"}, 400)
                    b["remote_devices"] = v
                for k_ in ("remote_enabled", "remote_eco"):
                    if k_ in b and not isinstance(b[k_], bool):
                        return self._ok({"error": "外出先からの操作の設定が正しくありません"}, 400)
                if "el_shared" in b:
                    v = b["el_shared"]
                    ok = isinstance(v, dict) and len(json.dumps(v)) <= 512 * 1024 and isinstance(v.get("at"), (int, float)) \
                        and isinstance(v.get("links", {}), dict) and isinstance(v.get("manual_ips", []), list) \
                        and all(re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}", str(x)) for x in v.get("manual_ips", [])) \
                        and isinstance(v.get("devices", ""), str)
                    if not ok:
                        return self._ok({"error": "「機器を直接つなぐ」の設定が正しくありません"}, 400)
                    b["el_shared"] = {"at": float(v["at"]), "by": str(v.get("by") or "")[:40], "enabled": bool(v.get("enabled")),
                                      "manual_ips": [str(x) for x in v.get("manual_ips", [])][:50],
                                      "links": {str(k): str(x) for k, x in v.get("links", {}).items()}, "devices": v.get("devices", "")}
                if "el_rescue_min" in b:
                    v = b["el_rescue_min"]
                    if isinstance(v, bool) or not isinstance(v, (int, float)) or not 1 <= v <= 30:
                        return self._ok({"error": "名乗りを頼む間隔は 1〜30分で選んでください"}, 400)
                if "el_rescue_repeat" in b:
                    v = b["el_rescue_repeat"]
                    if isinstance(v, bool) or not isinstance(v, (int, float)) or not 1 <= v <= 3:
                        return self._ok({"error": "送る回数は 1〜3回で選んでください"}, 400)
                    b["el_rescue_repeat"] = int(v)
                for k_ in ("el_rescue_ips", "el_known_ips"):
                    if k_ not in b:
                        continue
                    v = b[k_]
                    if not isinstance(v, list) or len(v) > 20 or not all(re.fullmatch(r"(192\.168|10\.\d{1,3})\.\d{1,3}\.\d{1,3}", str(x)) for x in v):
                        return self._ok({"error": "IP アドレスは家の中のもの（192.168.〇.〇 など）を入れてください"}, 400)
                if "run_alerts" in b:
                    v = b["run_alerts"]
                    if not isinstance(v, list) or len(v) > 30 or not all(
                            isinstance(x, dict) and re.fullmatch(r"[a-z_]+\.[a-z0-9_]+", str(x.get("entity", ""))) and str(x["entity"]).split(".")[0] in RUN_ALERT_DOMAINS
                            for x in v):
                        return self._ok({"error": "つけっぱなしのお知らせの機器が正しくありません"}, 400)
                    b["run_alerts"] = [{"entity": x["entity"], "name": str(x.get("name") or "")[:30],
                                        "hours": max(0.25, min(48.0, float(x.get("hours") or 2)))} for x in v]
                if "ss_aircon_entities" in b:
                    v = b["ss_aircon_entities"]
                    if not isinstance(v, list) or len(v) > 20 or not all(re.fullmatch(r"climate\.[a-z0-9_]+", str(x)) for x in v):
                        return self._ok({"error": "エアコンの選び方が正しくありません（climate.〇〇）"}, 400)
                if "ss_loads_items" in b:
                    v = b["ss_loads_items"]
                    if not isinstance(v, list) or len(v) > 10 or not all(isinstance(x, dict) and re.fullmatch(r"(switch|input_boolean)\.[a-z0-9_]+", str(x.get("entity", ""))) for x in v):
                        return self._ok({"error": "余剰で動かす機器は、スイッチ（switch.〇〇 / input_boolean.〇〇）を選んでください"}, 400)
                    b["ss_loads_items"] = [{"entity": x["entity"], "name": str(x.get("name") or "")[:30],
                                            "on_kw": max(0.3, min(10.0, float(x.get("on_kw") or 1.5))),
                                            "off_kw": max(0.1, min(10.0, float(x.get("off_kw") or 0.3)))} for x in v]
                for k_, lo, hi in (("ss_target_pct", 0, 100), ("ss_notify_kw", 0.3, 10), ("ss_notify_min", 5, 60), ("ss_aircon_kw", 0.3, 10),
                                   ("ss_aircon_offset", 0.5, 3), ("ss_loads_min", 5, 60), ("ss_notify_from", 0, 23), ("ss_notify_to", 1, 24),
                                   ("ss_aircon_from", 0, 23), ("ss_aircon_to", 1, 24), ("ss_loads_from", 0, 23), ("ss_loads_to", 1, 24)):
                    if k_ in b:
                        try:
                            b[k_] = max(lo, min(hi, float(b[k_])))
                        except (TypeError, ValueError):
                            return self._ok({"error": f"{k_} の値が正しくありません"}, 400)
                if "precond_rules" in b:
                    v = clean_precond(b["precond_rules"])
                    if v is None:
                        return self._ok({"error": "目標の時刻に快適に の設定が正しくありません"}, 400)
                    b["precond_rules"] = v
                if "demand_notify" in b:
                    if not isinstance(b["demand_notify"], list) or not all(re.fullmatch(r"notify\.[a-z0-9_]+", str(x)) for x in b["demand_notify"]):
                        return self._ok({"error": "通知先が正しくありません（notify.〇〇）"}, 400)
                # 夜の沸き上げの減らし方：「夜は止める」から勝手に変わらないように、確かめたうえでの変更だけ受け付ける
                nm_ok = b.pop("night_method_confirm", None) is True
                ip = client_ip_of(self)
                ua = self.headers.get("User-Agent", "")
                who = "Android" if "okhttp" in ua.lower() or "Android" in ua else "iPad・ブラウザ" if "Mozilla" in ua else (ua[:20] or "不明")
                if "night_method" in b:
                    v, old = b["night_method"], conf.get("night_method")
                    if v not in ("auto", "stop"):
                        return self._ok({"error": "夜の沸き上げの減らし方が正しくありません"}, 400)
                    if old == "stop" and v == "auto" and not nm_ok:
                        log(f"「夜は止める」をやめる変更を断りました（{who}・{ip}：確かめる画面を通っていません）")
                        return self._ok({"error": "「夜は止める」のままにしました。変えるときは、アプリを新しい版に更新して、確かめる画面で「変える」を押してください"}, 400)
                    if old != v:
                        # あとで「いつ・どこから変わったか」を画面で見られるように残す（サーバーの記録は古いものから消えるため）
                        conf["night_method_changed"] = {"at": int(time.time()), "from": old, "to": v, "who": who, "ip": ip}
                changes = []
                for k, v in b.items():
                    if k in allowed:
                        old = conf.get(k)
                        if old != v and isinstance(v, (str, int, float, bool)) and k not in SECRET_CONF:
                            changes.append(f"{k} {old}→{v}")
                        elif old != v:
                            changes.append(k)
                        conf[k] = v
                save_json(CONF_PATH, conf)
            eco_caps["set"] = None
            # 何がどう変わったか、どこから変えたか（あとで「勝手に変わった」を調べられるように）
            log("設定を変えました（" + who + f"・{ip}）：" + ("、".join(changes) if changes else "変更なし"))
            wake.set()
            if any(k.startswith("remote_") for k in b):
                remote_state["polled_at"] = 0
                remote_wake.set()
            res = public_state()
            ignored = [k for k in b if k not in allowed]
            if ignored:
                # 知らない項目は保存しない。画面が「保存できた」と思い込まないように、返す
                res["ignored"] = ignored
                print("保存しなかった設定の項目:", ignored, flush=True)
            return self._ok(res)
        if p == "/timers":
            # 追加：{entity, name, action, data, at（時刻・秒）または after_min}
            if not conf.get("ha_token"):
                return self._ok({"error": "サーバーに Home Assistant の鍵が登録されていません（アプリの「エアコンの自動温度調整」で登録してください）"})
            eid = str(b.get("entity") or "")
            if eid.split(".")[0] not in ("switch", "light", "fan", "input_boolean", "climate", "media_player") or not re.fullmatch(r"[a-z_]+\.[a-z0-9_]+", eid) \
                    or b.get("action") not in ("turn_on", "turn_off", "toggle", "set_hvac_mode"):
                return self._ok({"error": "機器か操作が正しくありません"})
            at = float(b["at"]) if b.get("at") else time.time() + float(b.get("after_min") or 0) * 60
            if at < time.time() - 60 or at > time.time() + 8 * 86400:
                return self._ok({"error": "時刻が正しくありません（1週間以内）"})
            t = {"id": uuid.uuid4().hex[:10], "entity": eid, "name": str(b.get("name") or "")[:60], "action": b["action"],
                 "data": b.get("data") or {}, "at": at, "by": str(b.get("by") or "")[:30], "created": time.time()}
            with lock:
                if b.get("replace"):
                    # 同じ機器の前のタイマーは消す
                    device_timers[:] = [x for x in device_timers if x["entity"] != eid]
                device_timers.append(t)
                save_json(TIMERS_PATH, device_timers)
            log(f"タイマーを設定しました：{t['name'] or eid} を {datetime.fromtimestamp(at).strftime('%m/%d %H:%M')} に{timer_label(t)}")
            return self._ok(timers_public())
        if p == "/away":
            # {until: 時刻（秒）, reheat_hours} / {cancel: true}
            with lock:
                if b.get("cancel"):
                    conf["away_until"] = 0
                else:
                    u = float(b.get("until") or 0)
                    if not (time.time() < u < time.time() + 31 * 86400):
                        return self._ok({"error": "帰る日時が正しくありません（1か月以内）"})
                    conf["away_until"] = u
                    if b.get("reheat_hours") is not None:
                        conf["away_reheat_hours"] = max(0.0, min(24.0, float(b["reheat_hours"])))
                save_json(CONF_PATH, conf)
            # 留守の設定・取り消しはアプリでの操作なので、リモコンなどの設定の優先を終わりにする
            override_end("アプリで留守を設定したため", restore=False)
            if b.get("cancel"):
                state.pop("away", None)
                if conf.get("eco_ip"):
                    eco_set(0xB0, b"\x41")
                log("留守を取り消しました（沸き上げを自動に戻しました）")
            else:
                state.pop("away", None)
                log(f"留守を設定しました：{datetime.fromtimestamp(conf['away_until']).strftime('%m/%d %H:%M')} に帰る予定")
            wake.set()
            return self._ok(public_state())
        if p == "/groups/run":
            # {id, action（省略時はボタンの設定どおり：on / off）}
            g = next((x for x in conf.get("groups") or [] if x.get("id") == b.get("id")), None)
            if not g:
                return self._ok({"error": "ボタンが見つかりません"})
            if not conf.get("ha_token"):
                return self._ok({"error": "サーバーに Home Assistant の鍵が登録されていません"})
            try:
                return self._ok(run_group(g, b.get("action") or g.get("action") or "off"))
            except Exception as e:
                return self._ok({"error": f"機器の一覧を読めませんでした（{e}）"})
        if p == "/timers/delete":
            with lock:
                before = len(device_timers)
                device_timers[:] = [x for x in device_timers if x["id"] != b.get("id") and not (b.get("entity") and x["entity"] == b.get("entity"))]
                save_json(TIMERS_PATH, device_timers)
            if len(device_timers) != before:
                log("タイマーを取り消しました")
            return self._ok(timers_public())
        if p == "/prep/cancel":
            prep_cancel()
            return self._ok(public_state())
        if p == "/prep/resume":
            prep_resume()
            return self._ok(public_state())
        if p == "/notify-test":
            # 知らせる先に、ためしのお知らせを送る
            if not conf.get("demand_notify"):
                return self._ok({"error": "知らせる先が選ばれていません"}, 400)
            errs = []
            for target in conf.get("demand_notify") or []:
                try:
                    ha_call("notify", str(target).split(".", 1)[1], {"title": "ホームパネル", "message": "ためしのお知らせです。届けば、知らせる先の設定はできています。"})
                except Exception as e:
                    errs.append(f"{target}：{e}")
            if errs:
                return self._ok({"error": "送れませんでした（" + "、".join(errs) + "）"}, 400)
            return self._ok({"ok": True, "to": conf.get("demand_notify")})
        if p == "/precond/preview":
            # 試算だけ（機器は動かさない）
            try:
                return self._ok({"plan": precond_preview(b.get("rule") or {})})
            except Exception as e:
                return self._ok({"error": str(e)}, 400)
        if p == "/cost-months/refresh":
            # 月ごとの電気代：Home Assistant の記録から今すぐ読み直す（2年分を初めて読むときは時間がかかるので、20秒で一度返す）
            t = threading.Thread(target=run_month_backfill, daemon=True)
            t.start()
            t.join(20)
            update_months()
            return self._ok(cost_months())
        if p == "/invite":
            try:
                code, inv = create_invite(b.get("hours", 24), b.get("uses", 3), b.get("label", ""), by=self.headers.get("User-Agent", "")[:40])
            except ValueError as e:
                return self._ok({"error": str(e)}, 400)
            log(f"家族に配る招待コードを作りました（{inv['label'] or inv['id']}・{(inv['expires'] - inv['created']) // 3600}時間・{inv['uses']}回）")
            return self._ok({"code": code, "id": inv["id"], "expires": inv["expires"], "uses": inv["uses"], "list": invite_public()})
        if p == "/invite/list":
            return self._ok({"list": invite_public()})
        if p == "/invite/revoke":
            if not revoke_invite(str(b.get("id") or "")):
                return self._ok({"error": "その招待コードは見つかりません"}, 400)
            log("招待コードを取り消しました")
            return self._ok({"list": invite_public()})
        if p == "/el-rescue/now":
            # 「名乗って」を今すぐ頼む（読み取りだけ。運転・温度は変えない）
            sent = el_rescue_tick(force=True)
            log("名乗りを今すぐ頼みました：" + ("、".join(sent) if sent else "相手なし"))
            return self._ok({"sent": sent, "error": el_rescue_state["error"], "at": el_rescue_state["last"]})
        if p == "/cost-months/manual":
            try:
                set_manual_month(b)
            except ValueError as e:
                return self._ok({"error": str(e)}, 400)
            log(f"月ごとの電気代を手で入れました：{b.get('ym')}" + ("（削除）" if b.get("delete") else ""))
            return self._ok(cost_months())
        if p == "/retry":
            log("手動で設定をやり直します")
            override_end("アプリで設定をやり直したため", restore=False)
            run_plan(manual=True)
            return self._ok(public_state())
        if p == "/override/clear":
            override_end("アプリで自動に戻したため")
            wake.set()
            return self._ok(public_state())
        if p == "/bath":
            res, err = bath_control(b.get("action"))
            if err:
                return self._ok({"error": err}, 400)
            eco_read()
            return self._ok(dict(public_state(), bath=res))
        if p == "/heat":
            err = heat_control(b.get("action"))
            eco_read()
            if err:
                return self._ok({"error": err}, 400)
            return self._ok(public_state())
        if p == "/diagnose":
            return self._ok({"text": diagnose()})
        if p == "/aiseg-test":
            v = aiseg_surplus_w()
            return self._ok({"ok": v is not None, "surplus_w": v, "power": state.get("power"), "error": state.get("aiseg_error")})
        if p == "/aiseg-circuits":
            try:
                pages = aiseg_circuit_pages()
            except Exception as e:
                return self._ok({"ok": False, "error": str(e)})
            eco_props = None
            if conf.get("eco_ip"):
                eco_power["ok"] = None  # もう一度試す
                try:
                    m = el.get(conf["eco_ip"], conf["eco_eoj"], [0x9F, 0x84, 0x85], timeout=5)
                    if m and 0x9F in m:
                        eco_props = ["%02X" % e for e in sorted(prop_map(m[0x9F]))]
                except Exception:
                    pass
            return self._ok({"ok": True, "pages": pages, "eco_direct": eco_power_w() if conf.get("eco_ip") else None,
                             "eco_ip": conf.get("eco_ip"), "eco_props": eco_props})
        if p == "/aiseg-probe":
            # 「回路ごとの使用電力量（日）」のページの読み方ごとに、読めた回路の名前を返す（200V の回路を探すため）
            rx = re.compile(r'<div class="a_label">(.*?)</div>\s*<div class="a_value">([0-9.,０-９．]*)\s*kWh</div>', re.S)
            res = {}
            for name, make in aiseg_page_patterns(date.today()):
                pages = []
                for i in range(1, 6):
                    path = make(i)
                    if path is None:
                        continue
                    try:
                        h = aiseg_open(path)
                        pages.append({"page": i, "circuits": [re.sub(r"<[^>]+>", "", a).strip() for a, _ in rx.findall(h)], "size": len(h)})
                    except Exception as e:
                        pages.append({"page": i, "error": str(e)[:120]})
                        break
                res[name] = pages
            return self._ok({"ok": True, "patterns": res, "inst": state.get("circuits_inst"), "now": circuits_now_safe(),
                             "daily": (energy.get("days", {}).get(date.today().isoformat()) or {}).get("circuits_kwh")})
        if p == "/aiseg-flow-probe":
            # 「いまの電力」の画面（電気の流れ）が、200V の回路の値をどこから取っているかを調べる
            out = {"pages": [], "scripts": {}, "endpoints": []}
            seen_js = set()
            for i in range(1, 6):
                try:
                    h = aiseg_open(f"/page/electricflow/1113?id={i}")
                except Exception as e:
                    out["pages"].append({"page": i, "error": str(e)[:120]})
                    break
                blocks = []
                for m_ in re.finditer(r'<div class="c_value">(.*?)</div>\s*<div class="c_device">(.*?)</div>', h, re.S):
                    a, b = m_.start(), m_.end()
                    blocks.append({"value": re.sub(r"\s+", " ", m_.group(1))[:80], "device": re.sub(r"<[^>]+>|\s+", " ", m_.group(2)).strip()[:60],
                                   "html": re.sub(r"\s+", " ", h[max(0, a - 300):b + 200])[:700]})
                srcs = re.findall(r'<script[^>]+src="([^"]+)"', h)
                inline = [re.sub(r"\s+", " ", x)[:1500] for x in re.findall(r"<script[^>]*>(.*?)</script>", h, re.S) if x.strip()]
                out["pages"].append({"page": i, "size": len(h), "circuits": blocks, "script_src": srcs, "inline": inline[:4],
                                     "ids": sorted(set(re.findall(r'id="([^"]*(?:value|watt|power|circuit|stage)[^"]*)"', h)))[:60]})
                for src in srcs:
                    if src in seen_js or len(seen_js) > 12:
                        continue
                    seen_js.add(src)
                    try:
                        js = aiseg_open(src if src.startswith("/") else "/" + src.lstrip("./"))
                        urls = sorted(set(re.findall(r"""["'](/(?:data|page|action)/[^"'\s]+)["']""", js)))
                        out["scripts"][src] = {"size": len(js), "urls": urls[:40],
                                               "hints": [re.sub(r"\s+", " ", js[max(0, m_.start() - 150):m_.end() + 250])[:500]
                                                         for m_ in re.finditer(r"electricflow|c_value|\.ajax|XMLHttpRequest|\$\.post|fetch\(", js)][:6]}
                        out["endpoints"] += urls
                    except Exception as e:
                        out["scripts"][src] = {"error": str(e)[:120]}
                if i > 1 and out["pages"][-1].get("circuits") == out["pages"][-2].get("circuits"):
                    break
            out["endpoints"] = sorted(set(out["endpoints"]))
            return self._ok(out)
        if p == "/aiseg-raw":
            # AiSEG2 のページ・データを、そのまま返す（調べるため。AiSEG2 の /page/・/data/ だけ）
            path = str(b.get("path") or "")
            if not re.match(r"^/(page|data)/[A-Za-z0-9_/?=&.,%-]+$", path):
                return self._ok({"error": "AiSEG2 の /page/ か /data/ のアドレスを指定してください"}, 400)
            try:
                return self._ok({"text": aiseg_open(path, post=bool(b.get("post")))[:200000]})
            except Exception as e:
                return self._ok({"error": str(e)})
        if p == "/discover":
            return self._ok({"devices": el.discover()})
        self._ok({"error": "not found"}, 404)


def main():
    load_invites()
    global el
    os.makedirs(DIR, exist_ok=True)
    local_token()  # このサーバーの中での作業用のトークンを、先に作っておく（homepanel-api が読む）
    el = Echonet()
    threading.Thread(target=loop, daemon=True).start()
    threading.Thread(target=energy_loop, daemon=True).start()
    threading.Thread(target=weather_loop, daemon=True).start()
    threading.Thread(target=climate_loop, daemon=True).start()
    threading.Thread(target=device_timer_loop, daemon=True).start()
    threading.Thread(target=ha_ws_loop, daemon=True).start()
    threading.Thread(target=el_rescue_loop, daemon=True).start()
    threading.Thread(target=run_alert_loop, daemon=True).start()
    threading.Thread(target=fuel_auto_loop, daemon=True).start()
    threading.Thread(target=months_loop, daemon=True).start()
    threading.Thread(target=precond_loop, daemon=True).start()
    threading.Thread(target=remote_loop, daemon=True).start()
    print(f"おひさま沸き上げのサービスを開始（画面用 127.0.0.1:{API_PORT}）", flush=True)
    ThreadingHTTPServer(("127.0.0.1", API_PORT), Api).serve_forever()


if __name__ == "__main__":
    main()
