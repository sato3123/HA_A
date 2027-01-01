"""ホームパネルのサーバー（homepanel-solar.py / homepanel-camera.py）の単体テスト。
実機（AiSEG2・エコキュート・Home Assistant）には何も送らない：通信する関数はテストの中で差し替える。
  python3 -m unittest discover -s server/tests -v
"""
import io
import json
import os
import tempfile
import time
import unittest
from datetime import date, datetime, timedelta

HERE = os.path.dirname(os.path.abspath(__file__))
SERVER = os.path.dirname(HERE)


def load(name, env):
    """サービスのファイルを、サーバーを起動せずに読み込む（最後の main の呼び出しは除く）"""
    for k, v in env.items():
        os.environ[k] = v
    src = open(os.path.join(SERVER, name), encoding="utf-8").read()
    idx = src.rfind("\nif __name__")
    g = {"__file__": os.path.join(SERVER, name), "__name__": "hp_test"}
    exec(compile(src[:idx], name, "exec"), g)
    return g


class FakeHandler:
    def __init__(self, headers=None, path="/status"):
        self.headers = headers or {}
        self.path = path


class FakeEl:
    def __init__(self):
        self.sent = []

    def setc(self, ip, eoj, epc, edt):
        self.sent.append((ip, eoj, epc, edt))
        return None

    def get(self, *a, **k):
        return {}


class SolarTestBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp()
        cls.m = load("homepanel-solar.py", {"SOLAR_DIR": cls.dir, "HOMEPANEL_HA_URL": "http://ha.test:8123"})

    def setUp(self):
        self.m["conf"]["hot_min_l"] = 0   # お湯の下限は、そのテスト（TestMinHot）だけで使う
        self.m["_auth_cache"].clear()
        self.m["_admin_cache"].clear()
        # Home Assistant の代わり：good は管理者、user は一般の人
        calls = self.calls = []

        def fake_status(path, tok):
            calls.append((path, tok))
            if path == "/api/":
                return 200 if tok in ("good", "user") else 401
            if path == "/api/error_log":
                return 200 if tok == "good" else 401
            return 404
        self.m["_ha_get_status"] = fake_status
        # WebSocket での管理者の確認（ログのファイルが無い Home Assistant OS 用）。ふだんは「わからない」
        self.ws_admin = set()
        self.real_is_admin = self.m["ha_token_is_admin"]
        self.m["ha_token_is_admin"] = lambda tok: tok in self.ws_admin


class TestAuth(SolarTestBase):
    def test_admin_by_websocket_when_error_log_missing(self):
        # /api/error_log が無い（404）Home Assistant でも、auth/current_user の is_admin で管理者とわかる
        self.assertFalse(self.m["check_ha_token"]("user", admin=True))
        self.ws_admin.add("user")
        self.m["_admin_cache"].clear()
        self.assertTrue(self.m["check_ha_token"]("user", admin=True))

    def test_no_token_is_rejected_even_without_forwarded_header(self):
        self.assertFalse(self.m["request_authorized"](FakeHandler({})))

    def test_forwarded_header_does_not_matter(self):
        self.assertFalse(self.m["request_authorized"](FakeHandler({"X-Forwarded-For": "127.0.0.1"})))

    def test_query_token_is_not_accepted(self):
        self.assertFalse(self.m["request_authorized"](FakeHandler({}, "/status?token=good")))

    def test_bad_token(self):
        self.assertFalse(self.m["request_authorized"](FakeHandler({"Authorization": "Bearer bad"})))

    def test_user_and_admin(self):
        u = FakeHandler({"Authorization": "Bearer user"})
        a = FakeHandler({"Authorization": "Bearer good"})
        self.assertTrue(self.m["request_authorized"](u))
        self.assertFalse(self.m["request_authorized"](u, admin=True))
        self.assertTrue(self.m["request_authorized"](a, admin=True))

    def test_local_token(self):
        tok = self.m["local_token"]()
        self.assertGreaterEqual(len(tok), 32)
        self.assertEqual(os.stat(self.m["LOCAL_TOKEN_PATH"]).st_mode & 0o777, 0o600)
        self.assertTrue(self.m["request_authorized"](FakeHandler({"Authorization": "Bearer " + tok}), admin=True))
        self.assertEqual(tok, self.m["local_token"](), "ローカルのトークンは毎回同じ")

    def test_cache_expires(self):
        h = FakeHandler({"Authorization": "Bearer user"})
        self.assertTrue(self.m["request_authorized"](h))
        n = len(self.calls)
        self.assertTrue(self.m["request_authorized"](h))
        self.assertEqual(len(self.calls), n, "キャッシュの間は Home Assistant に聞き直さない")
        for k in list(self.m["_auth_cache"]):
            self.m["_auth_cache"][k] -= self.m["AUTH_TTL_USER"] + 1
        self.assertTrue(self.m["request_authorized"](h))
        self.assertGreater(len(self.calls), n, "期限が過ぎたら聞き直す")

    def test_revoked_token_drops_from_cache(self):
        h = FakeHandler({"Authorization": "Bearer user"})
        self.assertTrue(self.m["request_authorized"](h))
        for k in list(self.m["_auth_cache"]):
            self.m["_auth_cache"][k] -= self.m["AUTH_TTL_USER"] + 1
        self.m["_ha_get_status"] = lambda path, tok: 401  # Home Assistant でトークンを消した
        self.assertFalse(self.m["request_authorized"](h))

    def test_needs_admin(self):
        na = self.m["needs_admin"]
        conf = self.m["conf"]
        self.assertTrue(na("/aiseg-raw", {}))
        self.assertTrue(na("/discover", {}))
        self.assertFalse(na("/heat", {}))
        self.assertTrue(na("/config", {"aiseg_password": "x"}))
        self.assertFalse(na("/config", {"aiseg_password": ""}))
        self.assertFalse(na("/config", {"eco_ip": conf.get("eco_ip")}), "同じ値を送るだけなら一般の人でもよい")
        self.assertTrue(na("/config", {"eco_ip": "192.168.1.250"}))
        self.assertFalse(na("/config", {"hot_margin_l": 80, "groups": []}))


class TestBody(SolarTestBase):
    def handler(self, body, length=None):
        h = self.m["Api"].__new__(self.m["Api"])
        h.headers = {"Content-Length": str(len(body) if length is None else length)}
        h.rfile = io.BytesIO(body)
        return h

    def test_ok(self):
        self.assertEqual(self.handler(b'{"a":1}')._body(), {"a": 1})

    def test_too_big(self):
        with self.assertRaises(self.m["BodyError"]) as c:
            self.handler(b"x", length=10 ** 7)._body()
        self.assertEqual(c.exception.code, 413)

    def test_negative(self):
        with self.assertRaises(self.m["BodyError"]) as c:
            self.handler(b"", length=-5)._body()
        self.assertEqual(c.exception.code, 400)

    def test_not_object(self):
        with self.assertRaises(self.m["BodyError"]) as c:
            self.handler(b"[1,2]")._body()
        self.assertEqual(c.exception.code, 400)

    def test_bad_json(self):
        with self.assertRaises(self.m["BodyError"]):
            self.handler(b"{x")._body()


class TestSaveJson(SolarTestBase):
    def test_atomic_and_private(self):
        p = os.path.join(self.dir, "t.json")
        self.m["save_json"](p, {"a": 1})
        with open(p) as f:
            self.assertEqual(json.load(f), {"a": 1})
        self.assertEqual(os.stat(p).st_mode & 0o777, 0o600)
        self.assertFalse(os.path.exists(p + ".tmp"))


class TestEchonet(SolarTestBase):
    def setUp(self):
        super().setUp()
        self.el = FakeEl()
        self.m["el"] = self.el

    def test_rejects_outside_addresses(self):
        self.assertFalse(self.m["is_el_entity"]("climate.el_8_8_8_8_013001"))
        self.assertTrue(self.m["is_el_entity"]("climate.el_192_168_1_50_013001"))
        with self.assertRaises(ValueError):
            self.m["el_call"]("climate.el_8_8_8_8_013001", "turn_on")
        self.assertEqual(self.el.sent, [])

    def test_climate_mode_temp_fan(self):
        self.m["el_call"]("climate.el_192_168_1_50_013001", "set_temperature", {"hvac_mode": "heat", "temperature": 25, "fan_mode": "3"})
        self.assertEqual([(e, d) for _, _, e, d in self.el.sent], [(0x80, b"\x30"), (0xB0, b"\x43"), (0xB3, bytes([25])), (0xA0, b"\x33")])

    def test_fan_only_ignores_temperature(self):
        self.m["el_call"]("climate.el_192_168_1_50_013001", "set_temperature", {"hvac_mode": "fan_only", "temperature": 25})
        self.assertNotIn(0xB3, [e for _, _, e, _ in self.el.sent])

    def test_unknown_service(self):
        with self.assertRaises(ValueError):
            self.m["el_call"]("switch.el_192_168_1_50_05fd01", "explode")


class TestGroups(SolarTestBase):
    def test_clean_groups(self):
        cg = self.m["clean_groups"]
        self.assertIsNone(cg([{"entities": ["shell_command.x"]}]))
        g = cg([{"name": "おやすみ", "entities": ["light.a", "switch.b"], "action": "nope"}])
        self.assertEqual(g[0]["action"], "off")


class TestMinHot(SolarTestBase):
    """お湯の残りを、決めた量より減らさない"""

    def setUp(self):
        super().setUp()
        m = self.m
        self.keep = {k: m[k] for k in ("el", "predict_span", "learn_draw_ratio", "heat_rate", "eco_read", "read_surplus", "run_plan", "prep_tick", "night_heat_tick", "hot_water_track")}
        self.kconf, self.kstate = dict(m["conf"]), dict(m["state"])
        m["el"] = self.el = FakeEl()
        self.pred = {}
        m["predict_span"] = lambda d, a, b: {"liters": self.pred.get(b - a, 0)}
        m["learn_draw_ratio"] = lambda: {"r": 1.0}
        m["heat_rate"] = lambda: (80.0, "test")
        self.eco = {"remain": 300, "tank": 460, "heating": False, "can_manual": True}
        m["eco_read"] = lambda: self.eco
        m["hot_water_track"] = lambda eco: None
        m["read_surplus"] = lambda: (-6000, "test")
        m["run_plan"] = lambda manual=False: None
        m["prep_tick"] = m["night_heat_tick"] = lambda eco, now: None
        m["conf"].update(hot_min_l=100, eco_ip="192.168.1.20", eco_eoj="026B01", enabled=False, heat_guard=True, heat_guard_kw=3, away_until=0, respect_external=True)
        m["state"].update(min_heat=None, override=None, night_stop=False, night_heat=None, prep=None, by_us=False, ext=None, away=None)
        m["guard"].update(active=False, over=0, cool_until=0)

    def tearDown(self):
        m = self.m
        m.update(self.keep)
        m["conf"].clear(); m["conf"].update(self.kconf)
        m["state"].clear(); m["state"].update(self.kstate)
        m["guard"].update(active=False, over=0, cool_until=0)

    def b0(self):
        return [x[3][0] for x in self.el.sent if x[2] == 0xB0]

    def test_starts_before_limit_and_stops_above(self):
        m = self.m
        m["state"]["night_stop"] = True
        m["tick"]()
        self.assertEqual(self.el.sent, [])
        self.eco["remain"] = 125
        m["tick"]()
        self.assertEqual(self.b0(), [0x42])
        self.assertIn("100L", m["auto_now"]()[0]["text"])
        # 買電が多くても止めない
        self.eco["heating"] = True
        for _ in range(8):
            m["tick"]()
        self.assertFalse(m["guard"]["active"])
        self.eco["remain"] = 181
        m["tick"]()
        self.assertEqual(self.b0(), [0x42, 0x43], "終わったら「夜は止める」の状態に戻す")
        self.assertFalse(m["state"]["min_heat"]["on"])

    def test_starts_early_from_forecast(self):
        m = self.m
        self.eco["remain"] = 260
        # 1時間後に始めても間に合う（260+80-150=190、260+160-200=220）
        self.pred = {1: 50, 2: 150, 3: 200}
        self.assertIsNone(m["min_hot_check"](self.eco, datetime.now())[0])
        # すぐに 180L 使う予想 → 80L になるので、いまから沸かす
        self.pred = {1: 180, 2: 200, 3: 220}
        why, goal = m["min_hot_check"](self.eco, datetime.now())
        self.assertIn("予想", why)
        self.assertGreaterEqual(goal, 290)

    def test_manual_stop_remote_stop_away_and_off(self):
        m = self.m
        self.eco["remain"] = 110
        m["tick"]()
        m["heat_control"]("auto")
        n = len(self.el.sent)
        m["tick"]()
        self.assertEqual(len(self.el.sent), n, "手で止めたら、すぐには沸かし直さない")
        # リモコンの「停止」が優先。「自動」なら下限を守る
        m["state"]["min_heat"] = None
        m["state"]["override"] = {"kind": "stop", "at": time.time(), "until": None, "before": {}}
        m["tick"]()
        self.assertEqual(len(self.el.sent), n)
        m["state"]["override"] = {"kind": "auto", "at": time.time(), "until": time.time() + 9999, "before": {}}
        m["tick"]()
        self.assertEqual(self.b0()[-1], 0x42)
        m["state"]["min_heat"] = None
        m["conf"]["hot_min_l"] = 0
        n = len(self.el.sent)
        m["tick"]()
        self.assertEqual(len(self.el.sent), n)

    def test_margin_keeps_limit(self):
        m = self.m
        m["conf"]["hot_margin_l"] = 50
        self.assertEqual(m["hot_margin"](), 100)
        m["conf"]["hot_margin_l"] = 150
        self.assertEqual(m["hot_margin"](), 150)


class TestExternalPriority(SolarTestBase):
    """リモコン・メーカーのアプリでの設定を優先する"""

    def setUp(self):
        super().setUp()
        m = self.m
        self.keep = {k: m[k] for k in ("el", "remain_pct", "hot_short", "run_plan", "read_surplus", "prep_tick", "night_heat_tick")}
        self.kconf, self.kstate = dict(m["conf"]), dict(m["state"])
        test = self

        class El(FakeEl):
            vals = {0xB0: 0x41, 0xB2: 0x42, 0xB6: 0x41, 0xC7: 0x42}

            def setc(self, ip, eoj, epc, edt):
                self.sent.append((epc, edt[0]))
                if epc in self.vals:
                    self.vals[epc] = edt[0]
                return None

            def get(self, ip, eoj, epcs, timeout=3):
                if epcs == [0x9E] or epcs == [0xB3] or epcs == [0xEA]:
                    return None
                return {**{k: bytes([v]) for k, v in self.vals.items()}, 0xE1: test.remain.to_bytes(2, "big"), 0xE2: (460).to_bytes(2, "big")}
        El.vals = dict(El.vals)
        self.remain = 250
        m["el"] = self.el = El()
        m["hot_short"] = lambda eco, now=None: None
        m["run_plan"] = lambda manual=False: self.fail("毎日の設定を送ってはいけない")
        m["read_surplus"] = lambda: (-5000, "test")
        m["conf"].update(eco_ip="192.168.1.20", eco_eoj="026B01", enabled=True, night_method="stop", shift=True, hot_auto=False,
                         start_hour=9, end_hour=16, plan_hour=20, respect_external=True, heat_guard=True, away_until=0)
        m["state"].update(ext=None, override=None, night_stop=False, night_pending=False, night_resume=False, night_heat=None, by_us=False, prep=None, away=None)
        m["guard"].update(active=False, over=0, cool_until=0)
        m["eco_read"]()

    def tearDown(self):
        m = self.m
        m.update(self.keep)
        m["conf"].clear(); m["conf"].update(self.kconf)
        m["state"].clear(); m["state"].update(self.kstate)
        m["guard"].update(active=False, over=0, cool_until=0)

    def kind(self):
        return (self.m["state"].get("override") or {}).get("kind")

    def test_own_writes_are_not_external(self):
        m = self.m
        for v in (0x43, 0x42, 0x43, 0x41, 0x43):
            m["eco_set"](0xB0, bytes([v]))
            m["eco_read"]()
            self.assertIsNone(self.kind(), hex(v))
        # 反映が遅れても（しばらく前の値が読めても）、外からとはみなさない
        m["eco_set"](0xB0, b"\x42")
        self.el.vals[0xB0] = 0x43
        m["eco_read"]()
        self.assertIsNone(self.kind())
        self.el.vals[0xB0] = 0x42
        m["eco_read"]()
        self.assertIsNone(self.kind())

    def test_boost_on_remote_wins_then_night_stop_returns(self):
        m = self.m
        m["eco_set"](0xB0, b"\x43"); m["eco_read"]()
        m["state"]["night_stop"] = True
        self.el.vals.update({0xB0: 0x42, 0xB2: 0x41})   # リモコンで沸き増し
        self.el.sent.clear()
        for _ in range(8):
            m["tick"]()
        self.assertEqual(self.kind(), "boost")
        self.assertEqual(self.el.sent, [], "買電が多くても、リモコンの沸き増しは止めない")
        self.assertIn("優先", m["state"]["status"])
        self.assertIn("沸き増し", m["auto_now"]()[0]["text"])
        # 終わったら、休む前の「夜は止める」に戻す
        self.el.vals.update({0xB0: 0x41, 0xB2: 0x42})
        m["eco_read"]()
        self.assertIsNone(self.kind())
        self.assertEqual(self.el.sent, [(0xB0, 0x43)])
        self.assertTrue(m["state"]["night_stop"])

    def test_boost_stays_manual_after_finish(self):
        m = self.m
        self.el.vals.update({0xB0: 0x42, 0xB2: 0x42})
        eco = m["eco_read"]()
        t = datetime.now()
        self.assertEqual(m["override_tick"](eco, t), "all")
        self.assertEqual(m["override_tick"](eco, t + timedelta(minutes=20)), "all")
        self.assertIsNone(m["override_tick"](eco, t + timedelta(minutes=31)))
        self.assertEqual(self.el.sent, [(0xB0, 0x41)])

    def test_stop_and_auto_on_remote(self):
        m = self.m
        self.el.vals[0xB0] = 0x43
        eco = m["eco_read"]()
        self.assertEqual(self.kind(), "stop")
        self.assertEqual(m["override_tick"](eco, datetime.now() + timedelta(days=5)), "all", "戻されるまで続ける")
        self.el.vals[0xB0] = 0x41
        m["eco_read"]()
        self.assertIsNone(self.kind())
        self.assertEqual(self.el.sent, [])
        # サーバーが夜を止めているときに、自動に戻された → 次の昼の始まりまで、止め直さない
        m["eco_set"](0xB0, b"\x43"); m["eco_read"]()
        self.el.vals[0xB0] = 0x41
        m["override_detect"](dict(eco, b0=0x41), datetime(2027, 1, 1, 21, 0))
        o = m["state"]["override"]
        self.assertEqual((o["kind"], o["until"]), ("auto", datetime(2027, 1, 2, 9, 0).timestamp()))
        self.assertIsNone(m["override_tick"](eco, datetime(2027, 1, 2, 9, 1)))

    def test_our_heating_ended(self):
        m = self.m
        # 途中で終わった → 1時間だけ休む。足りなくなりそうなら、すぐ戻る
        m["eco_set"](0xB0, b"\x42"); m["eco_read"]()
        self.el.vals[0xB0] = 0x41
        eco = m["eco_read"]()
        self.assertEqual(self.kind(), "ended")
        m["hot_short"] = lambda eco, now=None: "残り少ない"
        self.assertIsNone(m["override_tick"](eco, datetime.now()))
        # ほぼ満タンで終わった・アプリで始めた沸き増しが終わった → ふつうの終わり
        self.remain = 440
        m["eco_set"](0xB0, b"\x42"); m["eco_read"]()
        self.el.vals[0xB0] = 0x41
        m["eco_read"]()
        self.assertIsNone(self.kind())
        self.remain = 250
        m["heat_control"]("start"); m["eco_read"]()
        self.el.vals[0xB0] = 0x41
        m["eco_read"]()
        self.assertIsNone(self.kind())

    def test_app_and_switch_off(self):
        m = self.m
        self.el.vals[0xB0] = 0x43
        m["eco_read"]()
        self.assertEqual(self.kind(), "stop")
        m["heat_control"]("start"); m["eco_read"]()
        self.assertIsNone(self.kind(), "アプリで押したら、アプリが優先")
        self.el.vals[0xB0] = 0x43
        m["eco_read"]()
        m["override_end"]("test")
        self.assertEqual(self.el.sent[-1], (0xB0, 0x41))
        m["eco_read"]()
        m["conf"]["respect_external"] = False
        self.el.vals[0xB0] = 0x43
        m["eco_read"]()
        self.assertIsNone(self.kind())

    def test_shift_and_tank(self):
        m = self.m
        m["conf"]["night_method"] = "auto"
        self.el.vals[0xB6] = 0x43
        eco = m["eco_read"]()
        self.assertEqual(self.kind(), "tank")
        self.assertEqual(m["override_tick"](eco, datetime.now()), "plan")
        m["state"]["override"] = None
        e = dict(eco, shift_raw=0x41)
        m["override_detect"](e, datetime(2027, 1, 1, 21, 0))
        self.assertEqual(self.kind(), "shift")
        m["state"]["override"] = None
        # 昼に「ずらす」が終わるのは、エコキュートがその日の分を終えただけかもしれない
        m["override_detect"](dict(e, shift_raw=0x42), datetime(2027, 1, 2, 13, 0))
        self.assertIsNone(self.kind())

    def test_survives_restart(self):
        m = self.m
        self.assertIn("override", m["SAVE_KEYS"])
        self.assertIn("ext", m["SAVE_KEYS"])
        self.el.vals[0xB0] = 0x43
        m["eco_read"]()
        json.dumps({k: m["state"].get(k) for k in m["SAVE_KEYS"]})


class TestRemote(SolarTestBase):
    """外出先からの操作（Home Assistant 経由の中継）"""
    AC = "climate.el_192_168_1_12_013001"

    def setUp(self):
        super().setUp()
        m = self.m
        self.keep = {k: m[k] for k in ("el", "ha_req", "remote_user_name", "eco_read")}
        self.kconf = dict(m["conf"])
        self.kstate = m["state"].get("away")
        m["el"] = self.el = FakeEl()
        self.el.get = lambda ip, eoj, epcs, timeout=3: {0x80: b"\x30", 0xB3: bytes([26])}
        self.posts = []
        m["ha_req"] = lambda method, path, body=None: self.posts.append((method, path, body))
        m["remote_user_name"] = lambda uid: "母"
        m["eco_read"] = lambda: None
        m["conf"].update(remote_enabled=True, remote_eco=False, remote_devices=[{"id": self.AC, "name": "寝室"}], eco_ip="192.168.1.20", eco_eoj="026B01")
        m["remote_state"].update(props={}, results=[], seen=[], calls=[], pushed=None, pushed_at=0)
        self.n = 0

    def tearDown(self):
        m = self.m
        m.update(self.keep)
        m["conf"].clear(); m["conf"].update(self.kconf)
        m["state"]["away"] = self.kstate

    def go(self, target, service, data=None, req=None):
        self.n += 1
        return self.m["remote_handle"]({"req": req or f"r{self.n}", "target": target, "service": service, "data": data}, "u1", sleep=lambda s: None)

    def test_runs_and_returns_state(self):
        r = self.go(self.AC, "set_hvac_mode", '{"hvac_mode": "heat", "temperature": 22}')
        self.assertTrue(r["ok"], r)
        self.assertEqual([x[2:] for x in self.el.sent], [(0x80, b"\x30"), (0xB0, b"\x43"), (0xB3, bytes([22]))])
        method, path, body = self.posts[-1]
        self.assertEqual((method, path), ("POST", "/api/states/sensor.homepanel_remote"))
        a = body["attributes"]
        self.assertEqual(a["devices"][self.AC]["p"], {"80": "30", "B3": "1a"})
        self.assertEqual(a["results"][-1], {"req": "r1", "ok": True, "msg": ""})
        self.assertNotIn("母", json.dumps(a, ensure_ascii=False), "だれが操作したかは、Home Assistant の画面に出さない")

    def test_only_allowed(self):
        for t, s, d in (("climate.el_192_168_1_99_013001", "turn_on", None), ("eco", "boost", None), (self.AC, "open_cover", None),
                        (self.AC, "set_temperature", {"temperature": 50}), (self.AC, "set_temperature", {}), (self.AC, "set_hvac_mode", {"hvac_mode": "x"}),
                        ("lock.front", "unlock", None), (self.AC, "set_temperature", "{bad")):
            r = self.go(t, s, d)
            self.assertFalse(r["ok"], (t, s, d))
        self.assertEqual(self.el.sent, [])
        # お湯はりは、エコキュートを許していてもできない
        self.m["conf"]["remote_eco"] = True
        self.assertFalse(self.go("eco", "bath")["ok"])
        self.assertEqual(self.el.sent, [])
        # 全体をオフにすると、何も受け付けない
        self.m["conf"]["remote_enabled"] = False
        self.assertIsNone(self.go(self.AC, "turn_off"))
        self.assertEqual(self.el.sent, [])

    def test_eco_duplicate_and_limit(self):
        m = self.m
        m["conf"]["remote_eco"] = True
        self.assertTrue(self.go("eco", "boost", req="same")["ok"])
        self.assertIn((0xB0, b"\x42"), [x[2:] for x in self.el.sent])
        n = len(self.el.sent)
        self.assertIsNone(self.go("eco", "boost", req="same"))
        self.assertEqual(len(self.el.sent), n)
        m["state"]["away"] = "stop"
        self.assertIn("留守", self.go("eco", "boost")["msg"])
        m["state"]["away"] = None
        last = [self.go(self.AC, "turn_off") for _ in range(35)][-1]
        self.assertIn("1分", last["msg"])

    def test_clean_devices(self):
        c = self.m["clean_remote_devices"]
        self.assertIsNone(c([{"id": "climate.living"}]))
        self.assertIsNone(c([{"id": "climate.el_8_8_8_8_013001"}]))
        self.assertIsNone(c("x"))
        self.assertEqual(len(c([{"id": self.AC, "name": "a"}, {"id": self.AC}])), 1)


class TestKindGroups(SolarTestBase):
    """「すべての照明」のように、種類で選ぶボタン"""

    def setUp(self):
        super().setUp()
        m = self.m
        self.keep = {k: m[k] for k in ("ha_req", "ha_call", "el_call")}
        self.keep_el = m["conf"].get("el_devices")
        self.sent = []
        self.states = [{"entity_id": "light.a", "state": "on", "attributes": {}}, {"entity_id": "light.b", "state": "off", "attributes": {}},
                       {"entity_id": "light.c", "state": "unavailable", "attributes": {}}, {"entity_id": "light.led", "state": "on", "attributes": {}},
                       {"entity_id": "light.all", "state": "on", "attributes": {"entity_id": ["light.a", "light.led"]}},
                       {"entity_id": "switch.fridge", "state": "on", "attributes": {}}, {"entity_id": "cover.x", "state": "closed", "attributes": {}}]
        m["ha_req"] = lambda method, path, body=None: self.states
        m["ha_call"] = lambda d, s, data: self.sent.append((s, data["entity_id"]))
        m["el_call"] = lambda eid, s, data=None: self.sent.append((s, eid))
        m["conf"]["el_devices"] = [{"id": "light.el_192_168_1_30_029001", "name": "廊下"}]

    def tearDown(self):
        self.m.update(self.keep)
        self.m["conf"]["el_devices"] = self.keep_el

    def test_members_and_toggle(self):
        m = self.m
        g = m["clean_groups"]([{"id": "g1", "name": "照明", "action": "toggle", "kind": "light", "exclude": ["light.led"], "entities": []}])[0]
        el = "light.el_192_168_1_30_029001"
        self.assertEqual(m["group_members"](g), ["light.a", "light.b", el])
        # 1台ついている → 全部消す。冷蔵庫のスイッチ・外した照明・グループには送らない
        r = m["run_group"](g, "toggle")
        self.assertEqual((r["action"], r["done"]), ("off", 3))
        self.assertEqual(sorted(self.sent), sorted([("turn_off", "light.a"), ("turn_off", "light.b"), ("turn_off", el)]))
        # 全部消えている → 全部つける
        self.sent.clear(); self.states[0]["state"] = "off"
        self.assertEqual(m["run_group"](g, "toggle")["action"], "on")
        # あとから増えた照明も入る
        self.states.append({"entity_id": "light.new", "state": "off", "attributes": {}})
        self.assertIn("light.new", m["group_members"](g))

    def test_cover_and_validation(self):
        m = self.m
        cg = m["clean_groups"]
        g = cg([{"id": "c", "name": "カーテン", "action": "toggle", "kind": "cover"}])[0]
        self.assertEqual(m["run_group"](g, "toggle")["action"], "on")
        self.assertEqual(self.sent, [("open_cover", "cover.x")])
        self.assertIsNone(cg([{"kind": "switch"}]))
        self.assertIsNone(cg([{"kind": "light", "exclude": ["x y"]}]))
        # 古い版のアプリ（kind を知らない）が保存し直しても消えない。新しい版で種類をやめれば消える
        self.assertEqual(cg([{"id": "c", "name": "カーテン", "action": "toggle", "entities": []}], [g])[0]["kind"], "cover")
        self.assertNotIn("kind", cg([{"id": "c", "kind": "", "entities": ["cover.x"]}], [g])[0])


class TestHotWater(SolarTestBase):
    def setUp(self):
        super().setUp()
        self.days = self.m["energy"].setdefault("days", {})
        self.days.clear()

    def test_hot_clean_removes_zero_and_extreme(self):
        items = [(100, 300, True)] * 6 + [(0, 0, True), (900, 2000, True), (10, 30, True)]
        ok, removed = self.m["hot_clean"](items)
        self.assertEqual(len(ok), 6)
        self.assertEqual(removed, 3)

    def test_learn_loss_from_records(self):
        temps = {}
        for i in range(1, 15):
            d = date.today() - timedelta(days=i)
            th = [10.0] * 24
            rh, r = [], 400.0
            for h in range(24):
                rh.append(round(r, 1))
                r -= 0.02 * (65 - th[h])
            self.days[d.isoformat()] = {"remain_h": rh, "heat_h": [False] * 24, "hot_h": [0.0] * 24, "t_h": th, "t_mean": 10.0}
        lo = self.m["learn_loss"]()
        self.assertAlmostEqual(lo["k"], 0.02, delta=0.003)

    def test_usage_temperature_regression(self):
        for i in range(1, 61):
            d = date.today() - timedelta(days=i)
            t = 2 + (i * 5 % 13)
            tot = 400 - 8 * t
            hh = [0.0] * 24
            hh[20] = tot
            self.days[d.isoformat()] = {"hot_h": hh, "hot_use_l": tot, "t_mean": float(t)}
        typ = self.m["hot_day_type"](date.today())
        lr = self.m["learn_usage_temp"](typ)
        self.assertIsNotNone(lr)
        self.assertAlmostEqual(lr["b"], -8, delta=0.5)


class TestNightPlan(SolarTestBase):
    def test_flat_temperature_prefers_late(self):
        m = self.m
        m["conf"].update(tariff_plan="kepco_hapie_r", tariff_contract=10)
        base = datetime.combine(date.today(), datetime.min.time())
        m["_temps_cache"].update(at=time.time() + 10 ** 6, data={(base + timedelta(hours=h)).strftime("%Y-%m-%dT%H"): 10.0 for h in range(48)})
        pl = m["plan_night_heat"](300, base + timedelta(hours=20))
        start = datetime.fromtimestamp(pl["start"])
        self.assertGreaterEqual(start.hour, 2, "気温が同じなら、朝に近い時刻を選ぶ")
        self.assertLessEqual(pl["yen"], pl["early_yen"] + m["conf"]["night_late_tol_yen"] + 0.01)


class TestGuard(SolarTestBase):
    def test_pause_and_resume(self):
        m = self.m
        el = FakeEl()
        m["el"] = el
        m["conf"].update(eco_ip="192.168.1.20", heat_guard=True, heat_guard_kw=3)
        g = m["guard"]
        g.update(active=False, over=0, under=0, cool_until=0)
        now = [1000.0]
        real = m["time"].time
        m["time"].time = lambda: now[0]
        try:
            eco = {"heating": True, "manual": False, "can_manual": True, "remain": 300, "tank": 460}
            for _ in range(5):
                m["guard_tick"](eco, -4000, 15)
                now[0] += 15
            self.assertTrue(g["active"])
            self.assertEqual(el.sent[-1][2:], (0xB0, b"\x43"))
            eco["heating"] = False
            # 止めた直後に 2.6kW に下がった → エコキュートは約 1.4kW と覚える
            for _ in range(10):
                m["guard_tick"](eco, -2600, 15)
                now[0] += 15
            self.assertTrue(g["active"], "まだ戻すと目安を超えるので止めたまま")
            # 買電が 0.8kW に下がって5分たったら戻す（0.8 + 1.4 < 3 × 0.9）
            for _ in range(30):
                m["guard_tick"](eco, -800, 15)
                now[0] += 15
            self.assertFalse(g["active"])
            self.assertEqual(el.sent[-1][2:], (0xB0, b"\x41"))
        finally:
            m["time"].time = real


class TestGuardShort(SolarTestBase):
    """お湯が足りなくなりそうなときは、買電が多くても沸かす"""

    def setUp(self):
        super().setUp()
        m = self.m
        self.keep = {k: m[k] for k in ("el", "predict_span", "learn_draw_ratio", "prep_tick", "eco_read", "read_surplus", "away_tick", "night_heat_tick", "run_plan")}
        self.kconf = dict(m["conf"])
        self.khot = m["energy"].get("hot")
        self.kstate = dict(m["state"])
        m["el"] = self.el = FakeEl()
        m["energy"]["hot"] = []
        m["conf"].update(eco_ip="192.168.1.20", eco_eoj="026B01", heat_guard=True, heat_guard_kw=3, hot_auto=False)
        m["state"].update(prep=None, night_stop=False)
        m["guard"].update(active=False, over=0, under=0, cool_until=0, mode=None, short=None, short_logged=0)
        self.eco = {"heating": True, "manual": False, "can_manual": True, "remain": 300, "tank": 460}

    def tearDown(self):
        m = self.m
        m.update(self.keep)
        m["conf"].clear(); m["conf"].update(self.kconf)
        m["state"].clear(); m["state"].update(self.kstate)
        m["energy"]["hot"] = self.khot or []
        m["guard"].update(active=False, over=0, under=0, cool_until=0, short=None)

    def drop(self, a, b):
        t = time.time()
        self.m["energy"]["hot"] = [[t - 3000 + i * 300, a + (b - a) * i / 10] for i in range(11)]

    def test_hot_short_reasons(self):
        m, eco = self.m, self.eco
        self.assertIsNone(m["hot_short"](eco))
        self.assertIsNone(m["hot_short"]({"remain": None, "tank": 460}))
        self.assertIn("残り", m["hot_short"](dict(eco, remain=80)))
        # この1時間に 150L 使って残り 200L → あと1時間で足りなくなる
        self.drop(350, 200)
        self.assertIn("この1時間", m["hot_short"](dict(eco, remain=200)))
        # 残りがたっぷりなら、同じだけ使っても足りる
        self.drop(450, 300)
        self.assertIsNone(m["hot_short"](eco))
        # 値の小さなゆれは、使ったとは数えない
        t = time.time()
        m["energy"]["hot"] = [[t - 3000 + i * 60, 130 + (i % 2) * 5] for i in range(50)]
        self.assertIsNone(m["hot_short"](dict(eco, remain=130, heating=False)))
        # 予想より少ない（お湯の量の自動のとき）
        m["energy"]["hot"] = []
        m["predict_span"] = lambda d, a, b: {"liters": 250}
        m["learn_draw_ratio"] = lambda: {"r": 1.0}
        self.assertIsNone(m["hot_short"](dict(eco, remain=200)))
        m["conf"]["hot_auto"] = True
        self.assertIn("予想", m["hot_short"](dict(eco, remain=200)))
        self.assertIsNone(m["hot_short"](dict(eco, remain=260)))

    def test_not_paused_while_short(self):
        m = self.m
        self.drop(350, 200)
        self.eco["remain"] = 200
        for _ in range(10):
            m["guard_tick"](self.eco, -6000, 15)
        self.assertFalse(m["guard"]["active"])
        self.assertEqual(self.el.sent, [])
        self.assertTrue(m["guard_public"]()["short"])
        self.assertTrue(any("足りなくなりそう" in x["text"] for x in m["auto_now"]()))

    def test_resumes_when_short_during_pause(self):
        m = self.m
        for _ in range(5):
            m["guard_tick"](self.eco, -5000, 15)
        self.assertTrue(m["guard"]["active"])
        # 止めているあいだに「夜は止める」になっていても、足りなければ自動に戻す
        m["state"]["night_stop"] = True
        self.drop(300, 170)
        self.eco.update(remain=170, heating=False)
        m["guard_tick"](self.eco, -5000, 15)
        self.assertFalse(m["guard"]["active"])
        self.assertEqual(self.el.sent[-1][2:], (0xB0, b"\x41"))
        self.assertFalse(m["state"]["night_stop"])
        # 買電が多いままでも、また止めない
        self.eco["heating"] = True
        n = len(self.el.sent)
        for _ in range(10):
            m["guard_tick"](self.eco, -5000, 15)
        self.assertEqual(len(self.el.sent), n)

    def test_prep_is_watched_while_paused(self):
        """一時停止のあいだも夕方の準備を見張る（以前は tick が先に戻っていて、沸かし始められなかった）"""
        m = self.m
        called = []
        m["eco_read"] = lambda: self.eco
        m["read_surplus"] = lambda: (-5000, "test")
        m["away_tick"] = lambda eco: False
        m["night_heat_tick"] = lambda eco, now: None
        m["run_plan"] = lambda manual=False: None
        m["prep_tick"] = lambda eco, now: called.append(1)
        m["conf"].update(enabled=True)
        m["guard"].update(active=True, since=time.time(), mode=b"\x41", buy_before=5000, eco_w=1500, last_pause=time.time())
        self.eco["heating"] = False
        m["tick"]()
        self.assertEqual(called, [1])
        self.assertTrue(m["guard"]["active"])
        self.assertIn("一時停止", m["state"]["status"])


class TestHourlyFill(SolarTestBase):
    def test_200v_fills_and_100v_not_double(self):
        m = self.m
        m["energy"]["hours"].clear()
        m["energy5"].clear()
        d = date(2026, 11, 7)
        # 起動したとき：その時点の不足分は数えない
        m["aiseg_daily"].update(date=None, offset={})
        self.assertEqual(m["hourly_fill_tick"](d, {"エアコン200V": 3.0, "照明": 1.0}, datetime(2026, 11, 7, 10, 0)), {})
        # 照明はいまの電力で 200Wh 記録済み。エアコンは記録なし
        h = m["energy"]["hours"].setdefault("2026-11-07T10", {"use": 0.0, "gen": 0.0, "buy": 0.0, "sell": 0.0, "circuits": {}})
        h["circuits"]["照明"] = 200.0
        added = m["hourly_fill_tick"](d, {"エアコン200V": 3.5, "照明": 1.1}, datetime(2026, 11, 7, 10, 30))
        self.assertAlmostEqual(added["エアコン200V"], 500.0)
        self.assertNotIn("照明", added)
        self.assertAlmostEqual(h["circuits"]["エアコン200V"], 500.0)
        # 次の時間：増えた分だけ、その時間に入る
        added = m["hourly_fill_tick"](d, {"エアコン200V": 4.2, "照明": 1.1}, datetime(2026, 11, 7, 11, 5))
        self.assertAlmostEqual(added["エアコン200V"], 700.0)
        self.assertAlmostEqual(m["energy"]["hours"]["2026-11-07T11"]["circuits"]["エアコン200V"], 700.0)
        # 日が変わったとき：0 から数える
        added = m["hourly_fill_tick"](date(2026, 11, 8), {"エアコン200V": 0.3}, datetime(2026, 11, 8, 0, 10))
        self.assertAlmostEqual(added["エアコン200V"], 300.0)


class TestHotTrack(SolarTestBase):
    def test_jitter_not_counted_and_balance_cap(self):
        m = self.m
        m["energy"].setdefault("days", {}).pop("2026-11-05", None)
        m["hot_last"].update(remain=None, ref=None)
        m["state"]["hot_from_aiseg"] = False
        t0 = datetime(2026, 11, 5, 1, 0)
        seq = [200, 205, 200, 206, 199, 204, 200]  # 表示のゆれだけ
        for i, r in enumerate(seq):
            m["hot_water_track"]({"remain": r, "tank": 370}, t0 + timedelta(minutes=i))
        day = m["energy"]["days"]["2026-11-05"]
        self.assertEqual(day.get("hot_heat_l", 0), 0)
        self.assertEqual(day.get("hot_use_l", 0), 0)
        # 本当の沸き上げ：200 → 350
        for i, r in enumerate(range(210, 351, 10)):
            m["hot_water_track"]({"remain": r, "tank": 370}, t0 + timedelta(minutes=10 + i))
        self.assertAlmostEqual(day["hot_heat_l"], 150, delta=10)
        # AiSEG2 の使った量があるとき：ゆれで上がった分は収支の上限で切る
        m["state"]["hot_from_aiseg"] = True
        g = m["loss_liters"]
        m["loss_liters"] = lambda a, b: 0.0
        try:
            for i, r in enumerate([340, 352, 341, 353, 340, 354] * 5):
                m["hot_water_track"]({"remain": r, "tank": 370}, t0 + timedelta(minutes=40 + i))
            self.assertLessEqual(day["hot_heat_l"], 200 + 20)
        finally:
            m["loss_liters"] = g
            m["state"]["hot_from_aiseg"] = False


class TestSelfSuff(SolarTestBase):
    def setUp(self):
        super().setUp()
        m = self.m
        self.saved = {k: m["conf"].get(k) for k in m["DEFAULT_CONF"] if k.startswith("ss_")}
        self.saved["ha_token"] = m["conf"].get("ha_token")
        self.saved["demand_notify"] = m["conf"].get("demand_notify")
        m["ss"].update(sell_since=None, buy_since=None, notified_at=0, aircon={}, loads={})
        self.calls_ha = []
        self.states = {"climate.living": {"state": "cool", "attributes": {"temperature": 27}},
                       "switch.ev": {"state": "off", "attributes": {}}}
        self.g = {k: m[k] for k in ("ha_call", "ha_state")}
        m["ha_call"] = lambda d, sv, data: self.calls_ha.append((d, sv, data))
        m["ha_state"] = lambda e: self.states.get(e)
        m["conf"]["ha_token"] = "x"

    def tearDown(self):
        m = self.m
        m.update(self.g)
        for k, v in self.saved.items():
            m["conf"][k] = v

    def run_for(self, w, start, minutes):
        for i in range(minutes + 1):
            self.m["selfsuff_tick"](w, start + timedelta(minutes=i))
        return start + timedelta(minutes=minutes)

    def test_all_off_by_default(self):
        m = self.m
        for k in ("ss_notify", "ss_aircon", "ss_loads", "ss_partial", "ss_show"):
            self.assertFalse(m["DEFAULT_CONF"][k])
        self.run_for(3000, datetime(2026, 11, 7, 11, 0), 30)
        self.assertEqual(self.calls_ha, [])

    def test_notify_aircon_loads(self):
        m = self.m
        m["conf"].update(ss_notify=True, demand_notify=["notify.mobile_app_x"], ss_aircon=True, ss_aircon_entities=["climate.living"],
                         ss_loads=True, ss_loads_items=[{"entity": "switch.ev", "name": "EV", "on_kw": 1.5, "off_kw": 0.3}])
        t = self.run_for(2000, datetime(2026, 11, 7, 11, 0), 12)
        kinds = [(d, sv) for d, sv, _ in self.calls_ha]
        self.assertIn(("notify", "mobile_app_x"), kinds)
        self.assertIn(("climate", "set_temperature"), kinds)
        self.assertIn(("switch", "turn_on"), kinds)
        self.assertEqual([c for c in self.calls_ha if c[1] == "set_temperature"][0][2]["temperature"], 26.0)
        # 2時間以内は2回目の通知をしない
        n = sum(1 for d, _, _ in self.calls_ha if d == "notify")
        self.states["climate.living"]["attributes"]["temperature"] = 26.0
        self.run_for(2000, t, 20)
        self.assertEqual(sum(1 for d, _, _ in self.calls_ha if d == "notify"), n)
        # 買電が続いたら戻す・切る
        self.calls_ha.clear()
        self.run_for(-800, t + timedelta(minutes=30), 12)
        self.assertIn(("climate", "set_temperature", {"entity_id": "climate.living", "temperature": 27.0}), self.calls_ha)
        self.assertIn(("switch", "turn_off", {"entity_id": "switch.ev"}), self.calls_ha)

    def test_aircon_left_alone_if_person_changed(self):
        m = self.m
        m["conf"].update(ss_aircon=True, ss_aircon_entities=["climate.living"])
        t = self.run_for(2000, datetime(2026, 11, 7, 11, 0), 11)
        self.states["climate.living"]["attributes"]["temperature"] = 24  # 人が変えた
        self.calls_ha.clear()
        self.run_for(-800, t + timedelta(minutes=1), 12)
        self.assertEqual([c for c in self.calls_ha if c[1] == "set_temperature"], [])

    def test_partial_night_target(self):
        m = self.m
        d = date(2026, 11, 8)
        m["conf"]["hot_auto"], keep = False, m["conf"].get("hot_auto")
        m["state"]["solar_partial"] = {"date": d.isoformat(), "frac": 0.5}
        try:
            base = int(m["conf"].get("night_heat_pct", 50))
            self.assertEqual(m["night_target_pct"](d), min(100, int(round(base + (100 - base) * 0.5))))
            self.assertEqual(m["night_target_pct"](date(2026, 11, 9)), base)
        finally:
            m["state"]["solar_partial"] = None
            m["conf"]["hot_auto"] = keep


class TestInvites(SolarTestBase):
    def test_create_check_consume_revoke(self):
        m = self.m
        m["invites"]["list"] = []; m["invite_fail"].clear()
        code, inv = m["create_invite"](24, 2, "母のタブレット", now=1000.0)
        self.assertEqual(len(code), 8)
        self.assertTrue(all(ch in m["INVITE_ALPHA"] for ch in code))
        self.assertNotIn(code, json.dumps(m["invites"]), "コードそのものは残さない")
        pub = m["invite_public"](1000.0)
        self.assertEqual((pub[0]["status"], pub[0]["label"]), ("active", "母のタブレット"))
        self.assertNotIn("hash", pub[0])
        # 小文字・ハイフン・空白でもよい
        loose = code[:4].lower() + "-" + code[4:] + " "
        ok, err = m["check_invite"](loose, "192.168.1.70", now=1001.0)
        self.assertIsNone(err)
        self.assertEqual(ok["uses_left"], 2, "確かめるだけでは回数を使わない")
        m["check_invite"](code, "192.168.1.70", consume=True, now=1002.0)
        m["check_invite"](code, "192.168.1.70", consume=True, now=1003.0)
        self.assertIn("使い切りました", m["check_invite"](code, "192.168.1.70", now=1004.0)[1])
        # 期限
        c2, inv2 = m["create_invite"](1, 1, now=1000.0)
        self.assertIn("期限", m["check_invite"](c2, "192.168.1.71", now=1000.0 + 3601)[1])
        # 取り消し
        c3, inv3 = m["create_invite"](24, 1, now=1000.0)
        self.assertTrue(m["revoke_invite"](inv3["id"]))
        self.assertIn("取り消され", m["check_invite"](c3, "192.168.1.72", now=1005.0)[1])
        # 間違いが続くと止める（正しいコードでも）
        c4, _ = m["create_invite"](24, 5, now=1000.0)
        for _ in range(8):
            self.assertIn("ちがいます", m["check_invite"]("WRONG234", "192.168.1.73", now=1010.0)[1])
        self.assertIn("15分", m["check_invite"](c4, "192.168.1.73", now=1011.0)[1])
        self.assertIsNone(m["check_invite"](c4, "192.168.1.73", now=1010.0 + 901)[1])
        for bad in ((0, 1), (24 * 8, 1), (24, 0), (24, 11), ("x", 1), (True, 1)):
            with self.assertRaises(ValueError):
                m["create_invite"](*bad)
        self.assertTrue(m["needs_admin"]("/invite", {}))
        self.assertTrue(m["needs_admin"]("/invite/revoke", {}))
        m["invites"]["list"] = []

    def test_install_page_escapes_and_is_local_only(self):
        m = self.m
        m["invites"]["list"] = []; m["invite_fail"].clear()
        code, _ = m["create_invite"](24, 1)

        class H:
            def __init__(self, path, ip="127.0.0.1", fwd="192.168.1.80"):
                self.path = path; self.client_address = (ip, 1)
                self.headers = {"X-Forwarded-For": fwd, "Host": "192.168.1.46"}
                self.out = []; self.code = None; self.sent = {}

                class W:
                    def write(w, d): self.out.append(d)
                self.wfile = W()

            def send_response(self, c): self.code = c
            def send_header(self, k, v): self.sent[k] = v
            def end_headers(self): pass
            def _ok(self, body, code=200): self.code = code; self.out.append(json.dumps(body).encode())
        h = H("/install?c=%3Cscript%3E")
        self.assertTrue(m["serve_install"](h, "/install"))
        page = b"".join(h.out).decode()
        self.assertNotIn("<script>", page)
        self.assertIn("ちがいます", page)
        h = H("/install?c=" + code)
        m["serve_install"](h, "/install")
        self.assertIn("ダウンロード", b"".join(h.out).decode())
        # 家の外から（転送元が外の IP）は断る
        h = H("/install?c=" + code, fwd="8.8.8.8")
        m["serve_install"](h, "/install")
        self.assertEqual(h.code, 403)
        # APK を渡すと回数を使う
        apk = os.path.join(self.dir, "HomePanel.apk")
        with open(apk, "wb") as fp:
            fp.write(b"PK-apk")
        keep = m["APK_PATH"]; m["APK_PATH"] = apk
        try:
            h = H("/install/apk?c=" + code)
            m["serve_install"](h, "/install/apk")
            self.assertEqual((h.code, b"".join(h.out)), (200, b"PK-apk"))
            h = H("/install/apk?c=" + code)
            m["serve_install"](h, "/install/apk")
            self.assertEqual(h.code, 403)
        finally:
            m["APK_PATH"] = keep
            m["invites"]["list"] = []
        self.assertFalse(m["serve_install"](H("/status"), "/status"))


class TestBathButton(SolarTestBase):
    def test_start_stop_and_unsupported(self):
        m = self.m
        keep = dict(m["conf"]); real_el = m["el"]; caps = dict(m["eco_caps"])

        class El(FakeEl):
            def __init__(self, err=None):
                super().__init__(); self.err = err

            def setc(self, ip, eoj, epc, edt):
                self.sent.append((ip, eoj, epc, edt)); return self.err

            def get(self, ip, eoj, epcs, timeout=3):
                return {0xEA: b"\x41"} if 0xEA in epcs else {}
        try:
            m["conf"].update(eco_ip="192.168.1.20", eco_eoj="026B01")
            m["eco_caps"]["set"] = None
            m["el"] = el = El()
            r, err = m["bath_control"]("start")
            self.assertIsNone(err)
            self.assertEqual(el.sent, [("192.168.1.20", "026B01", 0xE3, b"\x41")])
            self.assertEqual(r["bath_state"], "filling")
            r, err = m["bath_control"]("stop")
            self.assertEqual(el.sent[-1][2:], (0xE3, b"\x42"))
            # 機種が 0xE3 の設定に対応していないときは送らない
            m["eco_caps"]["set"] = {0xB0, 0xC7}
            n = len(el.sent)
            r, err = m["bath_control"]("start")
            self.assertIsNone(r); self.assertIn("対応していません", err); self.assertEqual(len(el.sent), n)
            # 受け付けなかった
            m["eco_caps"]["set"] = None
            m["el"] = El("値（41）を受け付けませんでした")
            r, err = m["bath_control"]("start")
            self.assertIsNone(r); self.assertIn("受け付けませんでした", err)
            # おかしな操作・未登録
            self.assertIsNotNone(m["bath_control"]("fill")[1])
            m["conf"]["eco_ip"] = ""
            self.assertIn("登録されていません", m["bath_control"]("start")[1])
        finally:
            m["conf"].clear(); m["conf"].update(keep); m["el"] = real_el
            m["eco_caps"].clear(); m["eco_caps"].update(caps)


class TestElRescue(SolarTestBase):
    def test_targets_frame_and_interval(self):
        m = self.m
        keep = {k: m["conf"].get(k) for k in ("el_devices", "el_rescue", "el_rescue_ips", "el_rescue_min", "el_rescue_all", "el_rescue_repeat")}
        try:
            m["conf"].update(el_rescue=True, el_rescue_min=3, el_rescue_ips=["8.8.8.8", "192.168.1.30"],
                             el_devices=[{"id": "climate.el_192_168_1_12_013001"}, {"id": "light.el_192_168_1_20_029001"},
                                         {"id": "climate.el_192_168_1_12_013001"}])
            self.assertEqual(m["el_rescue_targets"](), ["192.168.1.12", "192.168.1.30"])
            f = m["el_rescue_frame"](0x1234)
            self.assertEqual(f.hex(), "1081123405ff010ef0016301d500")
            got = []
            m["el_rescue_state"]["last"] = 0
            self.assertEqual(m["el_rescue_tick"](1000.0, lambda d, ip: got.append(ip)), ["192.168.1.12", "192.168.1.30"])
            self.assertEqual(m["el_rescue_tick"](1100.0, lambda d, ip: got.append(ip)), [])  # 3分たっていない
            self.assertEqual(len(m["el_rescue_tick"](1200.0, lambda d, ip: got.append(ip))), 2)
            # 送る回数（2回なら2秒あけてもう一度）、今すぐ（force）、すべての機器
            m["conf"].update(el_rescue_repeat=2)
            got.clear(); waits = []
            self.assertEqual(m["el_rescue_tick"](1300.0, lambda d, ip: got.append(ip), force=True, sleep=waits.append), ["192.168.1.12", "192.168.1.30"])
            self.assertEqual((len(got), waits), (4, [2]))
            m["conf"].update(el_rescue_repeat=1, el_rescue_all=True,
                             el_devices=m["conf"]["el_devices"] + [{"id": "el_192_168_1_20_026b01", "name": "エコキュート"}])
            self.assertIn("192.168.1.20", m["el_rescue_targets"]())
            m["conf"]["el_rescue_all"] = False
            self.assertNotIn("192.168.1.20", m["el_rescue_targets"]())
            m["conf"]["el_rescue"] = False
            self.assertEqual(m["el_rescue_tick"](5000.0, lambda d, ip: got.append(ip)), [])
        finally:
            m["conf"].update(keep)


class TestEveningPrep(SolarTestBase):
    def test_prep_targets_use_plus_margin_until_night_heat(self):
        m = self.m
        today = date.today()
        days = m["energy"].setdefault("days", {})
        saved_days = dict(days)
        keep_conf = {k: m["conf"].get(k) for k in ("hot_auto", "prep_hour", "night_start_hour", "hot_margin_l", "hot_extra", "eco_ip", "eco_eoj", "hot_temp_learn")}
        stubs = {k: m[k] for k in ("temp_factor", "loss_liters", "heat_rate", "el", "eco_auto", "eco_pause")}
        calls = []

        class FakeEl:
            def setc(self, ip, eoj, epc, edt):
                calls.append((epc, edt))
                return None
        try:
            days.clear()
            for i in range(1, 29):
                hh = [0.0] * 24
                for h in range(17, 23):
                    hh[h] = 30.0 + (i % 4) * 5  # 夕方〜夜に 180〜270L
                hh[1] = 10.0  # 深夜に少し
                days[(today - timedelta(days=i)).isoformat()] = {"hot_h": hh, "hot_use_l": sum(hh)}
            m["conf"].update(hot_auto=True, prep_hour=17, night_start_hour=23, hot_margin_l=100, hot_extra=[], eco_ip="192.168.1.9",
                             eco_eoj="026b01", hot_temp_learn=False)
            m["temp_factor"] = lambda d: (1.0, None)
            m["loss_liters"] = lambda a, b: 0.0
            m["heat_rate"] = lambda: (100.0, "test")
            m["el"] = FakeEl()
            m["eco_auto"] = lambda reason: calls.append(("auto", reason))
            m["eco_pause"] = lambda reason: calls.append(("pause", reason))
            m["state"]["night_heat"] = {"start": datetime.combine(today + timedelta(days=1), datetime.min.time()).replace(hour=3).timestamp()}
            m["state"]["prep"] = None
            m["state"]["night_stop"] = False
            m["guard"]["active"] = False
            # 今夜の沸き上げ（翌3時）まで：17〜24時の予想（上位25%寄り）＋ 0〜3時 ＋ 余裕100L
            need = m["evening_need"](today)
            self.assertEqual(need["to"], 27)
            self.assertGreaterEqual(need["predicted"], need["avg"])
            self.assertEqual(need["need"], need["predicted"] + 100)
            self.assertGreater(need["predicted"], 6 * 30 + 10 - 1)
            eco = {"remain": 150, "tank": 460, "heating": False, "can_manual": True}
            # 14時：まだ始めない（間に合う時刻を計算するだけ）
            m["prep_tick"](eco, datetime.combine(today, datetime.min.time()).replace(hour=14))
            self.assertFalse(m["state"]["prep"]["heating"])
            # 16時半：沸かし始める（買電の一時停止中でも）
            m["guard"]["active"] = True
            m["guard"]["mode"] = b"\x41"
            m["prep_tick"](eco, datetime.combine(today, datetime.min.time()).replace(hour=16, minute=30))
            self.assertTrue(m["state"]["prep"]["heating"])
            self.assertIn((0xB0, b"\x42"), calls)
            # 目標まで沸いたらやめる
            eco["remain"] = m["state"]["prep"]["target"]
            m["prep_tick"](eco, datetime.combine(today, datetime.min.time()).replace(hour=17, minute=5))
            self.assertFalse(m["state"]["prep"]["heating"])
            # 夕方の時刻に目標に届いた → その日の計画を基準にする
            at = lambda h, mi=0: datetime.combine(today, datetime.min.time()).replace(hour=h, minute=mi)
            m["prep_tick"](eco, at(17, 6))
            met = m["state"]["prep"]["met"]
            self.assertEqual(met["predicted"], need["predicted"])
            m["state"]["prep"]["stopped_at"] = 0
            n_calls = len(calls)
            # 19〜21時：予想の範囲でお湯を使って減っていく → 沸かし足さない（以前は、ここで沸かし足していた）
            target = met["target"]
            for i, (h, mi) in enumerate([(19, 0), (19, 30), (20, 0), (20, 30), (21, 0)]):
                eco["remain"] = target - int(need["predicted"] * 0.9 * (i + 1) / 5)
                m["prep_tick"](eco, at(h, mi))
                self.assertFalse(m["state"]["prep"]["heating"], f"{h}:{mi:02d} に沸かし足してしまった（残り {eco['remain']}L）")
            self.assertEqual(len(calls), n_calls)
            # 予想と余裕を使い切って、ほとんど空（10%未満）→ 沸かし足す
            eco["remain"] = 30
            m["prep_tick"](eco, at(21, 30))
            self.assertTrue(m["state"]["prep"]["heating"])
            self.assertIn((0xB0, b"\x42"), calls[n_calls:])
            # 残りの予想＋20L まで沸いたらやめる
            eco["remain"] = m["state"]["prep"]["floor"] + 25
            m["prep_tick"](eco, at(21, 50))
            self.assertFalse(m["state"]["prep"]["heating"])
            rest = m["evening_need"](today, 20)
            self.assertLess(rest["need"], need["need"])
            # 昼に余った電気で沸かす目標：今夜の分＋翌日分（タンクの95%まで）
            m["state"]["eco"] = {"tank": 460}
            m["conf"]["hot_store_tomorrow"] = True
            t, how = m["day_store_target"](datetime.combine(today, datetime.min.time()).replace(hour=11))
            self.assertIn("翌日分", how)
            self.assertLessEqual(t, int(460 * 0.95))
            self.assertGreater(t, need["need"] - 1)
            m["conf"]["hot_store_tomorrow"] = False
            self.assertEqual(m["day_store_target"]()[0], int(460 * 0.95))
        finally:
            days.clear(); days.update(saved_days)
            m["conf"].update(keep_conf)
            m.update(stubs)
            m["state"]["night_heat"] = None
            m["state"]["prep"] = None
            m["state"]["eco"] = None
            m["conf"]["hot_store_tomorrow"] = True
            m["guard"]["active"] = False


class TestDrawRatio(SolarTestBase):
    def test_ratio_learned_from_remaining_drop(self):
        m = self.m
        days = m["energy"].setdefault("days", {})
        saved = dict(days)
        g = m["learn_loss"]
        try:
            days.clear()
            m["learn_loss"] = lambda: {"k": 0.0, "n": 0, "how": ""}
            self.assertEqual(m["learn_draw_ratio"]()["r"], 1.0)  # 記録なし
            for i in range(1, 8):
                rh, uh = [None] * 24, [0.0] * 24
                rem = 400.0
                for h in range(24):
                    rh[h] = rem
                    if 18 <= h <= 21:
                        uh[h] = 50.0
                        rem -= 30.0  # 使った 50L で、残りは 30L 減る
                days[(date.today() - timedelta(days=i)).isoformat()] = {"remain_h": rh, "heat_h": [False] * 24, "hot_h": uh, "t_h": [10.0] * 24}
            self.assertAlmostEqual(m["learn_draw_ratio"]()["r"], 0.6, places=2)
        finally:
            days.clear(); days.update(saved)
            m["learn_loss"] = g


class TestStoreAheadCost(SolarTestBase):
    def test_day_vs_night(self):
        m = self.m
        g = {k: m[k] for k in ("outdoor_temps", "rate_at")}
        keep = m["conf"].get("tariff_sell")
        try:
            m["outdoor_temps"] = lambda: {}
            m["rate_at"] = lambda dt: 28.0
            now = datetime.combine(date.today(), datetime.min.time()).replace(hour=11)
            m["conf"]["tariff_sell"] = 8.0
            r = m["store_ahead_cost"](now)
            self.assertTrue(r["cheaper"], r)
            self.assertLess(r["day"], r["night"])
            m["conf"]["tariff_sell"] = 40.0  # 売電が高い（昔の固定価格買取など）なら夜に沸かす
            self.assertFalse(m["store_ahead_cost"](now)["cheaper"])
            m["rate_at"] = lambda dt: None
            self.assertTrue(m["store_ahead_cost"](now)["cheaper"])
        finally:
            m.update(g)
            m["conf"]["tariff_sell"] = keep


# ---- 設定の保存：すべての項目が保存でき、読み直しても残ること。アプリが送る項目が、サーバーで受け付ける項目であること ----
CONFIG_SAMPLES = {
    # 項目: (送る値, 保存されるはずの値（省略＝送った値）)
    "enabled": (True,), "eco_ip": ("192.168.1.9",), "eco_eoj": ("026B02",), "meter_ip": ("192.168.1.10",), "meter_eoj": ("028802",),
    "start_hour": (11,), "end_hour": (16,), "threshold_w": (1500,), "stop_buy_w": (400,), "plan_hour": (21,), "shift": (False,),
    "night_method": ("stop",), "stop_min_pct": (40,), "safety_hour": (5,), "safety_pct": (25,), "ensure_pct": (50,), "lat": (35.6,), "lon": (139.7,),
    "aiseg_url": ("http://192.168.1.216",), "aiseg_user": ("aiseg2",), "aiseg_password": ("pw-test",), "night_heat_pct": (60,),
    "hot_store_tomorrow": (False,), "hot_auto": (True,), "hot_margin_l": (120,), "prep_hour": (18,), "night_start_hour": (22,),
    "heat_rate_lph": (150,), "heat_guard": (False,), "respect_external": (False,), "hot_min_l": (120,), "heat_guard_kw": (2.5,), "night_late": (False,), "night_end_hour": (6,), "tank_temp": (70,), "tank_temp_auto": (False,), "bath_early": (False,), "aiseg_to_ha": (False,),
    "tank_loss_w_per_k": (1.2,), "night_late_tol_yen": (2.0,), "hot_temp_learn": (False,), "el_rescue": (False,), "el_rescue_min": (5,), "el_rescue_all": (True,), "el_rescue_repeat": (2,), "remote_enabled": (True,), "remote_eco": (True,), "remote_devices": ([{"id": "climate.el_192_168_1_12_013001", "name": "寝室"}],),
    "el_rescue_ips": (["192.168.1.30"],), "el_known_ips": (["192.168.1.12"],), "ha_token": ("token-test",),
    "climate_enabled": (True,), "climate_rules": ([{"entity": "climate.x", "enabled": True, "min": 20, "max": 26, "source": "sensor.t"}],),
    "tariff_plan": ("custom",), "tariff_contract": (40,), "tariff_fuel": (-1.5,), "tariff_sell": (8.5,),
    "tariff_custom": ({"basic": 1000, "day_rate": 30, "night_rate": 25, "night_start": 23, "night_end": 7},), "tariff_discounts": (["d1"],),
    "power_devices": ([{"name": "x", "ip": "192.168.1.20", "eoj": "028801", "type": "meter"}],), "pv_kw": (5.5,), "pv_tilt": (20,),
    "pv_azimuth": (10,), "solar_need_kwh": (6,), "away_until": (1999999999,), "away_reheat_hours": (4,), "demand_target": ("use",),
    "demand_limit_kw": (5,), "demand_margin_kw": (0.3,), "demand_notify": (["notify.mobile_app_x"],), "demand_enabled": (True,),
    "ss_show": (True,), "ss_target_pct": (70, 70.0), "ss_notify": (True,), "ss_notify_kw": (2.0,), "ss_notify_min": (20, 20.0),
    "ss_notify_from": (10, 10.0), "ss_notify_to": (16, 16.0), "ss_aircon": (True,), "ss_aircon_entities": (["climate.living"],),
    "ss_aircon_kw": (1.5,), "ss_aircon_offset": (2.0,), "ss_aircon_from": (11, 11.0), "ss_aircon_to": (17, 17.0), "ss_loads": (True,),
    "ss_loads_min": (5, 5.0), "ss_loads_from": (8, 8.0), "ss_loads_to": (14, 14.0), "ss_partial": (True,),
    "ss_loads_items": ([{"entity": "switch.ev", "name": "EV", "on_kw": 3, "off_kw": 0.3}],
                       [{"entity": "switch.ev", "name": "EV", "on_kw": 3.0, "off_kw": 0.3}]),
    "el_devices": ([{"id": "climate.el_192_168_1_12_013001", "name": "寝室", "room": "寝室"}],),
    "hot_extra": ([{"date": date.today().isoformat(), "liters": 100, "part": "evening", "note": "来客"}],),
    "groups": ([{"id": "g1", "name": "おやすみ", "icon": "🌙", "action": "off", "entities": ["light.a"]}],),
    "run_alerts": ([{"entity": "climate.living", "name": "リビング エアコン", "hours": 3}],
                   [{"entity": "climate.living", "name": "リビング エアコン", "hours": 3.0}]),
    "el_shared": ({"at": 1764370000.5, "by": "リビングのタブレット", "enabled": True, "manual_ips": ["192.168.1.12"],
                   "links": {"climate.el_192_168_1_12_013001": "climate.bedroom"}, "devices": "[]"},
                  {"at": 1764370000.5, "by": "リビングのタブレット", "enabled": True, "manual_ips": ["192.168.1.12"],
                   "links": {"climate.el_192_168_1_12_013001": "climate.bedroom"}, "devices": "[]"}),
    "precond_rules": ([{"id": "p1", "entity": "climate.living", "time": "18:00", "temp": 26, "mode": "cool", "days": [0, 1, 2, 3, 4],
                        "early_min": 120, "adjust": 1, "power_kw": 0.9, "enabled": True}],
                      [{"id": "p1", "entity": "climate.living", "name": "", "enabled": True, "mode": "cool", "time": "18:00", "temp": 26.0,
                        "days": [0, 1, 2, 3, 4], "early_min": 120, "adjust": 1, "power_kw": 0.9, "source": "", "notify": False, "holiday_skip": True}]),
}
# サーバーの設定で、画面からは変えないもの（理由）
CONFIG_NOT_FROM_SCREEN = {
    "ha_url": "サーバーの起動時に Home Assistant のアドレスが決まっているときは、画面からは変えない（鍵をほかへ送らせないため）",
}


class TestConfigSave(unittest.TestCase):
    """実際に HTTP で /config に送って、保存・読み直し・ファイルへの書き込みを確かめる"""

    @classmethod
    def setUpClass(cls):
        import threading
        from http.server import ThreadingHTTPServer
        cls.dir = tempfile.mkdtemp()
        cls.m = load("homepanel-solar.py", {"SOLAR_DIR": cls.dir, "HOMEPANEL_HA_URL": "http://ha.test:8123"})
        m = cls.m
        # 外への通信はしない
        m["outdoor_temps"] = lambda: {}
        m["forecast_mean"] = lambda d: None
        m["rate_at"] = lambda dt: None
        cls.token = m["local_token"]()
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), m["Api"])
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.url = f"http://127.0.0.1:{cls.srv.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def req(self, method, path, body=None):
        import urllib.request
        data = json.dumps(body).encode() if body is not None else None
        r = urllib.request.Request(self.url + path, data=data, method=method,
                                   headers={"Authorization": "Bearer " + self.token, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(r, timeout=30) as res:
                return res.status, json.loads(res.read() or b"{}")
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def test_every_key_has_a_sample(self):
        missing = set(self.m["DEFAULT_CONF"]) - set(CONFIG_SAMPLES) - set(CONFIG_NOT_FROM_SCREEN)
        self.assertEqual(missing, set(), "新しい設定の項目は、CONFIG_SAMPLES に保存のテストを足してください")

    def test_each_key_saves_and_persists(self):
        m = self.m
        secret = m["SECRET_CONF"]
        failed = []
        for k, v in CONFIG_SAMPLES.items():
            send, want = v[0], (v[1] if len(v) > 1 else v[0])
            code, res = self.req("POST", "/config", {k: send})
            if code != 200 or "error" in res:
                failed.append(f"{k}: {code} {res.get('error')}")
                continue
            if k in (res.get("ignored") or []):
                failed.append(f"{k}: 受け付けられませんでした")
                continue
            # 画面に返る設定（秘密の項目は「登録済み」だけ）
            code, st = self.req("GET", "/status")
            c = st.get("config") or {}
            if k in secret:
                if not c.get(k + "_set") or k in c:
                    failed.append(f"{k}: 秘密の項目の扱いが違います")
            elif k == "el_shared":
                # 大きいので /status には時刻だけ。中身は /el-shared で読む
                code, es = self.req("GET", "/el-shared")
                if c.get("el_shared_at") != want["at"] or es != want:
                    failed.append(f"{k}: 読み直すと {es!r}")
            elif c.get(k) != want:
                failed.append(f"{k}: 読み直すと {c.get(k)!r}（送ったのは {send!r}）")
            # ファイルにも書かれている（再起動しても残る）
            with open(m["CONF_PATH"], encoding="utf-8") as f:
                saved = json.load(f)
            if saved.get(k) != want:
                failed.append(f"{k}: ファイルには {saved.get(k)!r}")
        self.assertEqual(failed, [])

    def test_night_stop_is_not_changed_without_confirmation(self):
        m = self.m
        cur = lambda: self.req("GET", "/status")[1]["config"]
        self.req("POST", "/config", {"night_method": "stop"})
        # 確かめていない変更（古い版のアプリなど）は断る
        code, res = self.req("POST", "/config", {"night_method": "auto"})
        self.assertEqual(code, 400)
        self.assertIn("夜は止める", res["error"])
        self.assertEqual(cur()["night_method"], "stop")
        # ほかの設定を変えても変わらない
        self.req("POST", "/config", {"shift": True, "start_hour": 10, "enabled": False})
        self.assertEqual(cur()["night_method"], "stop")
        # 確かめた変更は受け付け、いつ・どこから変わったかを残す
        code, res = self.req("POST", "/config", {"night_method": "auto", "night_method_confirm": True})
        self.assertEqual(code, 200)
        self.assertNotIn("ignored", res)
        c = cur()
        self.assertEqual((c["night_method"], c["night_method_changed"]["from"], c["night_method_changed"]["to"]), ("auto", "stop", "auto"))
        self.assertNotIn("night_method_confirm", c)
        self.assertEqual(self.req("POST", "/config", {"night_method": "x"})[0], 400)
        self.assertEqual(self.req("POST", "/config", {"night_method": "stop"})[0], 200)

    def test_rejected_values_report_errors(self):
        for k, bad in (("ss_aircon_entities", ["light.x"]), ("el_rescue_ips", ["8.8.8.8"]), ("demand_notify", ["mail.x"]),
                       ("ss_loads_items", [{"entity": "climate.x"}]), ("hot_extra", [{"date": "tomorrow"}]), ("ss_target_pct", "abc"), ("run_alerts", [{"entity": "lock.front", "hours": 2}])):
            code, res = self.req("POST", "/config", {k: bad})
            self.assertEqual(code, 400, k)
            self.assertIn("error", res, k)

    def test_unknown_key_is_reported(self):
        code, res = self.req("POST", "/config", {"no_such_setting": 1})
        self.assertEqual(code, 200)
        self.assertEqual(res.get("ignored"), ["no_such_setting"])

    def test_apps_send_only_known_keys(self):
        """Android 版・iPad 版が /config に送る項目が、すべてサーバーで受け付ける項目であること（打ち間違いで黙って捨てられないように）"""
        import glob
        import re
        root = os.path.dirname(SERVER)
        sent = {}
        for f in glob.glob(os.path.join(root, "app/src/main/java/jp/home/panel/*.kt")):
            with open(f, encoding="utf-8") as fh:
                src = fh.read()
            for rx in (r'setServerConf\(\s*"([a-z0-9_]+)"', r'\bsave\(\s*"([a-z0-9_]+)"\s+to', r',\s*"(tariff_[a-z0-9_]+)"\s+to',
                       r'(?:serverPost|serverCall)\("/config",\s*JSONObject\(\)\.put\("([a-z0-9_]+)"'):
                for k in re.findall(rx, src):
                    sent.setdefault(k, os.path.basename(f))
        with open(os.path.join(root, "web/app.js"), encoding="utf-8") as fh:
            web = fh.read()
        # iPad 版：loadSolar("/config", { 項目: … }) の最初の項目（中の { … } は機器の中身なので数えない）
        for k in re.findall(r'(?:loadSolar|solarApi)\("/config",\s*\{\s*([a-z][a-z0-9_]*)\s*:', web):
            sent.setdefault(k, "app.js")
        for k in re.findall(r'data-set="ss(?:Bool|Num)" data-id="([a-z0-9_]+)"', web) + re.findall(r'ssChips\("([a-z0-9_]+)"', web) + \
                re.findall(r'ssOption\("([a-z0-9_]+)"', web):
            sent.setdefault(k, "app.js")
        for k in re.findall(r'ssHours\(c, "([a-z0-9_]+)"', web):
            sent.setdefault(k + "_from", "app.js")
            sent.setdefault(k + "_to", "app.js")
        # 本文を組み立てて送る項目（自動温度調整・Home Assistant の鍵・AiSEG2・発電の設定など）
        for k in ("climate_enabled", "climate_rules", "ha_token", "aiseg_url", "aiseg_password", "power_devices", "lat", "lon",
                  "demand_enabled", "demand_limit_kw", "demand_margin_kw", "demand_notify", "demand_target", "start_hour", "end_hour",
                  "plan_hour", "shift", "threshold_w", "enabled"):
            sent.setdefault(k, "MainViewModel.kt")
        self.assertGreater(len(sent), 40)
        unknown = {k: f for k, f in sent.items() if k not in self.m["DEFAULT_CONF"] and k not in CONFIG_NOT_FROM_SCREEN}
        self.assertEqual(unknown, {}, "アプリが送っているのに、サーバーが受け付けない設定の項目")


class TestWebParseNum(unittest.TestCase):
    """iPad 版で入れた数字の読み取り（全角・単位つき）。node が無ければ飛ばす"""

    def test_parse_num(self):
        import re
        import shutil
        import subprocess
        node = shutil.which("node")
        if not node:
            self.skipTest("node がありません")
        with open(os.path.join(os.path.dirname(SERVER), "web/app.js"), encoding="utf-8") as fh:
            src = fh.read()
        m = re.search(r"  function parseNum\(t\) \{.*?\n  \}\n", src, re.S)
        self.assertIsNotNone(m, "app.js に parseNum がありません")
        cases = {"８．５": 8.5, "16円/kWh": 16, "1,200円": 1200, "2,5": 2.5, "－１．５": -1.5, " 25℃ ": 25, "abc": None, "": None}
        js = m.group(0) + "console.log(JSON.stringify(" + json.dumps(list(cases)) + ".map(parseNum)));"
        out = json.loads(subprocess.run([node, "-e", js], capture_output=True, text=True, timeout=30).stdout)
        self.assertEqual(out, list(cases.values()))


class TestCameraConfigSave(unittest.TestCase):
    """カメラの設定：保存して読み直せること、保存できないカメラはエラーで知らせること"""

    @classmethod
    def setUpClass(cls):
        import threading
        from http.server import ThreadingHTTPServer
        cls.dir = tempfile.mkdtemp()
        cls.m = load("homepanel-camera.py", {"CAMERA_DIR": cls.dir, "HOMEPANEL_HA_URL": "http://ha.test:8123"})
        cls.m["ensure_workers"] = lambda: None  # 記録は始めない
        cls.token = cls.m["local_token"]()
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), cls.m["Api"])
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls.url = f"http://127.0.0.1:{cls.srv.server_address[1]}"

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    req = TestConfigSave.req

    def test_save_cameras_and_threshold(self):
        cams = [{"id": "c1", "name": "玄関", "kind": "ha", "entity": "camera.genkan"},
                {"id": "c2", "name": "庭", "kind": "rtsp", "url": "rtsp://192.168.1.60/stream"}]
        code, res = self.req("POST", "/config", {"cameras": cams, "threshold": 3.0, "ha_token": "t"})
        self.assertEqual(code, 200, res)
        with open(self.m["CONF_PATH"], encoding="utf-8") as f:
            saved = json.load(f)
        self.assertEqual([c["id"] for c in saved["cameras"]], ["c1", "c2"])
        self.assertEqual(saved["threshold"], 3.0)
        self.assertEqual(saved["ha_token"], "t")
        # url を送らなければ、前の url のまま
        code, res = self.req("POST", "/config", {"cameras": [{"id": "c2", "name": "庭", "kind": "rtsp"}]})
        self.assertEqual(code, 200, res)
        with open(self.m["CONF_PATH"], encoding="utf-8") as f:
            self.assertEqual(json.load(f)["cameras"][0]["url"], "rtsp://192.168.1.60/stream")

    def test_bad_camera_is_reported_not_dropped(self):
        before = [dict(c) for c in self.m["conf"]["cameras"]]
        code, res = self.req("POST", "/config", {"cameras": [{"id": "x", "name": "裏", "kind": "rtsp", "url": "http://evil/"}]})
        self.assertEqual(code, 400)
        self.assertIn("裏", res.get("error", ""))
        self.assertEqual(self.m["conf"]["cameras"], before)


class TestRunAlert(SolarTestBase):
    def test_alert_once_per_run(self):
        m = self.m
        keep = {k: m["conf"].get(k) for k in ("run_alerts", "ha_token", "demand_notify")}
        g = {k: m[k] for k in ("ha_state", "ha_call")}
        calls = []
        now = time.time()
        st = {"climate.living": {"state": "heat", "last_changed": datetime.fromtimestamp(now - 4 * 3600).astimezone().isoformat(),
                                 "attributes": {"friendly_name": "リビング"}},
              "light.hall": {"state": "off", "last_changed": datetime.fromtimestamp(now - 9 * 3600).astimezone().isoformat()}}
        try:
            m["ha_state"] = lambda e: st[e]
            m["ha_call"] = lambda d, sv, data: calls.append((d, sv, data))
            m["conf"].update(ha_token="x", demand_notify=["notify.mobile_app_x"],
                             run_alerts=[{"entity": "climate.living", "name": "", "hours": 3}, {"entity": "light.hall", "name": "廊下", "hours": 1}])
            m["run_alert_state"]["sent"].clear()
            self.assertEqual(m["run_alert_tick"](now), ["climate.living"])
            self.assertEqual(len(calls), 1)
            self.assertIn("つけっぱなし", calls[0][2]["title"])
            self.assertIn("暖房", calls[0][2]["message"])
            self.assertEqual(m["run_alert_tick"](now + 60), [])  # 同じ運転では1回だけ
            st["climate.living"]["state"] = "off"
            m["run_alert_tick"](now + 120)
            st["climate.living"].update(state="cool", last_changed=datetime.fromtimestamp(now + 180).astimezone().isoformat())
            self.assertEqual(m["run_alert_tick"](now + 3600), [])  # まだ1時間
            self.assertEqual(m["run_alert_tick"](now + 180 + 3 * 3600 + 1), ["climate.living"])  # 次の運転でまた知らせる
        finally:
            m.update(g)
            m["conf"].update(keep)


class TestFuelAuto(SolarTestBase):
    SAMPLE = """燃料費調整単価のお知らせ
  ２．電気供給条件（低圧）
                    最初の15kWhまで（1契約）   15kWh超過分（1kWh）
     10月分          12円84銭                 0円86銭           0円86銭      53,500
     11月分         ▲18円90銭                ▲1円26銭          ▲1円26銭      51,000
  ３．電気特定小売供給約款
     11月分         ▲30円00銭                ▲2円00銭
"""

    def test_parse(self):
        p = self.m["parse_kepco_fuel"]
        self.assertEqual(p(self.SAMPLE, 10), 0.86)
        self.assertEqual(p(self.SAMPLE, 11), -1.26)  # 特定小売供給約款の行ではなく、電気供給条件（低圧）の行
        self.assertIsNone(p(self.SAMPLE, 12))
        self.assertIsNone(p("関係のない文書", 10))

    def test_tick_learns_new_months_and_is_used(self):
        m = self.m
        keep = m["conf"].get("tariff_plan")
        try:
            pr = next(x for x in m["tariffs"]()["providers"] if x["id"] == "kepco")
            m["conf"]["tariff_plan"] = pr["plans"][0]["id"]
            m["fuel_data"].clear()
            asked = []

            def fetch(url):
                asked.append(url)
                return self.SAMPLE if url.endswith(("202610.ashx", "202611.ashx")) else None
            now = datetime(2026, 10, 5, 12, 0)
            new = m["fuel_auto_tick"](now, fetch)
            # 10月分（9月に使った分）は単価表に入っているので読まない。11月分 → 10月に使った分
            self.assertEqual(new, {"2026-10": -1.26})
            self.assertTrue(all("kepco.jp" in u for u in asked))
            _, fuel, auto = m["adders_of"](pr, datetime(2026, 10, 20))
            self.assertEqual((fuel, auto), (-1.26, True))
            # 分かっている月（10月分 = 9月に使った分 0.86 円）が合わなければ、新しい値も使わない
            m["fuel_data"].clear()
            wrong = self.SAMPLE.replace("0円86銭", "9円99銭")
            self.assertEqual(m["fuel_auto_tick"](now, lambda u: wrong if u.endswith(("202610.ashx", "202611.ashx")) else None), {})
            self.assertIn("合わない", m["fuel_data"]["kepco"]["error"])
        finally:
            m["conf"]["tariff_plan"] = keep
            m["fuel_data"].clear()


class TestCostMonths(SolarTestBase):
    def test_months_net_and_backfill(self):
        m = self.m
        keep = dict(m["conf"])
        m["conf"].update(tariff_plan="kepco_hapie_r", tariff_contract=10, tariff_sell=8.5)
        try:
            hours = []
            for d in range(1, 31):
                for h in range(24):
                    hours.append({"h": f"2026-09-{d:02d}T{h:02d}", "buy": 500.0, "sell": 1000.0 if 10 <= h < 14 else 0.0, "gen": 0.0, "use": 0.0})
            rows = m["months_from_hours"](hours)
            r = rows["2026-09"]
            self.assertFalse(r["partial"])
            self.assertEqual(r["sell_kwh"], 120.0)
            self.assertEqual(r["sell_yen"], 1020)
            self.assertEqual(r["net_yen"], r["total_yen"] - r["sell_yen"])
            # Home Assistant の長期統計から（偽物の問い合わせ）
            now = datetime(2026, 11, 12, 22, 0)

            def req(msgs, timeout=60):
                q = msgs[0]
                if q["type"] == "energy/get_prefs":
                    return [{"energy_sources": [{"type": "grid", "flow_from": [{"stat_energy_from": "sensor.buy"}], "flow_to": [{"stat_energy_to": "sensor.sell"}]},
                                                {"type": "solar", "stat_energy_from": "sensor.pv"}]}]
                self.assertEqual(q["type"], "recorder/statistics_during_period")
                self.assertEqual(q["period"], "hour")
                st = datetime.fromisoformat(q["start_time"]).replace(tzinfo=None)
                if st < datetime(2026, 10, 1):
                    return [{}]
                rows = {"sensor.buy": [], "sensor.sell": []}
                t = st
                while t < datetime.fromisoformat(q["end_time"]).replace(tzinfo=None) and t < now:
                    ms = int(t.timestamp() * 1000)
                    rows["sensor.buy"].append({"start": ms, "change": 0.4})
                    rows["sensor.sell"].append({"start": ms, "change": 0.2})
                    t += timedelta(hours=1)
                return [rows]
            out = m["ha_month_backfill"](now, req)
            self.assertIn("2026-10", out)
            self.assertTrue(out["2026-10"]["complete"])
            self.assertFalse(out["2026-10"]["partial"])
            self.assertAlmostEqual(out["2026-10"]["buy_kwh"], 0.4 * 24 * 31, delta=1)
            self.assertFalse(out["2026-11"]["complete"])
            # 一覧：サーバーの記録が月の初めから無い月は Home Assistant の記録を使う
            m["energy"]["months"] = {"2026-10": dict(out["2026-10"], src="server", partial=True, total_yen=1)}
            cm = m["cost_months"]()
            got = {x["ym"]: x for x in cm["months"]}
            self.assertEqual(got["2026-10"]["src"], "ha")
            # 2年前の同じ月まで（25か月）問い合わせる
            asked = []

            def req2(msgs, timeout=60):
                if msgs[0]["type"] == "energy/get_prefs":
                    return req(msgs)
                asked.append(datetime.fromisoformat(msgs[0]["start_time"]).replace(tzinfo=None).strftime("%Y-%m"))
                return [{}]
            saved = m["energy"].pop("months_ha", None)
            m["ha_month_backfill"](now, req2)
            self.assertEqual(len(asked), 25)
            self.assertEqual(asked[0], "2024-11")
            m["energy"]["months_ha"] = saved
            # 手で入れた月（検針票）はいちばん優先。消すと元に戻る
            r = m["set_manual_month"]({"ym": "2024-11", "total_yen": "12345", "sell_yen": 2000, "buy_kwh": 410}, now)
            self.assertEqual((r["net_yen"], r["src"], r["buy_kwh"]), (10345, "manual", 410.0))
            m["set_manual_month"]({"ym": "2026-10", "total_yen": 9000}, now)
            got = {x["ym"]: x for x in m["cost_months"]()["months"]}
            self.assertEqual(got["2024-11"]["total_yen"], 12345)
            self.assertEqual(got["2026-10"]["src"], "manual")
            self.assertEqual(got["2026-10"]["sell_yen"], 0)
            m["set_manual_month"]({"ym": "2026-10", "delete": True}, now)
            got = {x["ym"]: x for x in m["cost_months"]()["months"]}
            self.assertEqual(got["2026-10"]["src"], "ha")
            for bad in ({"ym": "2026-12", "total_yen": 1}, {"ym": "2020-01", "total_yen": 1}, {"ym": "2026-13", "total_yen": 1},
                        {"ym": "2026-01"}, {"ym": "2026-01", "total_yen": -5}, {"ym": "2026-01", "total_yen": "abc"},
                        {"ym": "2026-01", "total_yen": True}, {"ym": "x", "total_yen": 1}):
                with self.assertRaises(ValueError, msg=str(bad)):
                    m["set_manual_month"](bad, now)
        finally:
            m["conf"].clear(); m["conf"].update(keep)
            for k in ("months", "months_ha", "months_manual"):
                m["energy"].pop(k, None)


class TestPrecond(SolarTestBase):
    def slots(self, start, n, tout=32.0, price=30.0, surplus_until=None):
        out = []
        for i in range(n):
            t = start + timedelta(minutes=15 * i)
            out.append({"t": t, "tout": tout, "price": price, "sell": 8.5, "surplus": 3.0 if surplus_until and t < surplus_until else 0.0})
        return out

    def test_clean(self):
        c = self.m["clean_precond"]
        self.assertIsNone(c([{"entity": "light.x", "time": "18:00"}]))
        self.assertIsNone(c([{"entity": "climate.a", "time": "25:00"}]))
        r = c([{"entity": "climate.a", "time": "18:00", "temp": 40, "adjust": 9}])[0]
        self.assertEqual((r["temp"], r["adjust"], r["mode"], r["enabled"]), (30.0, 2, "auto", True))

    def test_late_start_when_flat_price(self):
        m = self.m
        rule = m["clean_precond"]([{"entity": "climate.a", "time": "18:00", "temp": 26, "mode": "cool", "adjust": 1, "early_min": 120}])[0]
        start = datetime(2026, 8, 1, 16, 0)
        pl = m["precond_plan"](rule, 28.0, self.slots(start, 8), 0, {})
        self.assertEqual(pl["mode"], "cool")
        self.assertEqual(len(pl["steps"]), 1, "単価が同じなら温度は変えない")
        self.assertGreaterEqual(pl["start"], "2026-08-01T17:00", "単価が同じなら遅めにつける")
        self.assertLessEqual(pl["end_temp"], 26.3)
        self.assertLessEqual(pl["yen"], pl["baseline_yen"] + 0.01)

    def test_uses_surplus_early_and_deeper(self):
        m = self.m
        rule = m["clean_precond"]([{"entity": "climate.a", "time": "18:00", "temp": 26, "mode": "cool", "adjust": 2, "early_min": 180}])[0]
        start = datetime(2026, 8, 1, 15, 0)
        pl = m["precond_plan"](rule, 28.0, self.slots(start, 12, price=40.0, surplus_until=datetime(2026, 8, 1, 16, 30)), 0, {})
        self.assertLess(pl["start"], "2026-08-01T16:30", "余る電気のあるうちにつける")
        self.assertLess(pl["yen"], pl["baseline_yen"])
        self.assertLessEqual(pl["end_temp"], 26.3)

    def test_tick_runs_and_stops_on_manual(self):
        m = self.m
        rule = m["clean_precond"]([{"id": "r1", "entity": "climate.a", "time": "18:00", "temp": 26, "mode": "cool", "adjust": 0, "early_min": 60}])[0]
        keep = dict(m["conf"])
        m["conf"]["precond_rules"] = [rule]
        state = {"state": "off", "attributes": {"current_temperature": 29.0, "temperature": 24, "friendly_name": "リビング"}}
        sent = []
        real = (m["ha_state"], m["precond_inputs"], m["time"].time)
        now_ts = [1000.0]
        try:
            m["ha_state"] = lambda eid: state
            m["precond_inputs"] = lambda a, b: self.slots(a, int((b - a).total_seconds() // 900))
            m["time"].time = lambda: now_ts[0]
            m["precond_state"].clear()
            t = datetime(2026, 8, 3, 16, 40)  # 月曜
            m["precond_tick"](t, lambda x: sent.append(x))
            self.assertEqual(sent, [])
            st = m["precond_state"]["r1"]
            self.assertIn("つける予定", st["status"])
            at = datetime.strptime(st["plan"]["start"], "%Y-%m-%dT%H:%M")
            now_ts[0] += 3600
            m["precond_tick"](at, lambda x: sent.append(x))
            self.assertEqual(sent[0]["data"], {"hvac_mode": "cool", "temperature": 26.0})
            state.update(state="cool", attributes=dict(state["attributes"], temperature=26.0))
            now_ts[0] += 300
            m["precond_tick"](at + timedelta(minutes=5), lambda x: sent.append(x))
            self.assertIsNone(st.get("stopped"))
            # 人が 24℃ に変えた → 今日はもう触らない
            state["attributes"]["temperature"] = 24.0
            now_ts[0] += 300
            m["precond_tick"](at + timedelta(minutes=10), lambda x: sent.append(x))
            self.assertIn("手で操作", st["stopped"])
            self.assertEqual(len(sent), 1)
        finally:
            m["ha_state"], m["precond_inputs"], m["time"].time = real
            m["conf"].clear(); m["conf"].update(keep)

    def test_skip_when_already_running(self):
        m = self.m
        rule = m["clean_precond"]([{"id": "r2", "entity": "climate.a", "time": "18:00", "temp": 26, "mode": "cool", "early_min": 60}])[0]
        keep = dict(m["conf"])
        m["conf"]["precond_rules"] = [rule]
        real = m["ha_state"]
        try:
            m["ha_state"] = lambda eid: {"state": "cool", "attributes": {"current_temperature": 27.0, "temperature": 27}}
            m["precond_state"].clear()
            sent = []
            m["precond_tick"](datetime(2026, 8, 3, 17, 30), lambda x: sent.append(x))
            self.assertEqual(sent, [])
            self.assertIn("すでに動いている", m["precond_state"]["r2"]["status"])
        finally:
            m["ha_state"] = real
            m["conf"].clear(); m["conf"].update(keep)


class TestHeatTemp(SolarTestBase):
    def test_reads_heat_temp_from_ecocute(self):
        m = self.m
        keep = dict(m["conf"]); real_el = m["el"]

        class FakeEl:
            def __init__(self, b3): self.b3 = b3
            def get(self, ip, eoj, epcs, timeout=None):
                if epcs == [0xB3]:
                    return {0xB3: self.b3} if self.b3 is not None else None
                if epcs == [0x9E]:
                    return None
                return {0xE1: (300).to_bytes(2, "big"), 0xE2: (460).to_bytes(2, "big"), 0xB2: b"\x42"}
        try:
            m["conf"].update(eco_ip="192.168.1.9", eco_eoj="026b01", tank_temp=65, tank_temp_auto=True)
            m["heat_temp_state"].update(value=None, at=0, tried=0, error=None)
            m["el"] = FakeEl(bytes([75]))
            eco = m["eco_read"]()
            self.assertEqual(eco["heat_temp"], 75)
            self.assertEqual(m["tank_temp_eff"](), (75.0, "エコキュートから"))
            # 自動をやめると設定の値
            m["conf"]["tank_temp_auto"] = False
            self.assertEqual(m["tank_temp_eff"]()[0], 65.0)
            # 温度でない値（おまかせなど）は使わない
            m["conf"]["tank_temp_auto"] = True
            m["heat_temp_state"].update(value=None, at=0, tried=0, error=None)
            m["el"] = FakeEl(b"\xfd")
            m["eco_read"]()
            self.assertIsNone(m["heat_temp_state"]["value"])
            self.assertIn("温度ではありません", m["heat_temp_state"]["error"])
            self.assertEqual(m["tank_temp_eff"]()[0], 65.0)
        finally:
            m["el"] = real_el
            m["conf"].clear(); m["conf"].update(keep)
            m["heat_temp_state"].update(value=None, at=0, tried=0, error=None)


class TestHaWebSocket(SolarTestBase):
    """スケジュール・オートメーションからの ECHONET Lite の操作（イベント homepanel_el）を受け取れること"""

    def test_frames_round_trip(self):
        import socket as so
        a, b = so.socketpair()
        try:
            self.m["_ws_send"](a, {"type": "ping", "x": "あ" * 200})
            self.assertEqual(self.m["_ws_recv"](b), {"type": "ping", "x": "あ" * 200})
        finally:
            a.close(); b.close()

    def test_loop_receives_event_and_operates(self):
        import socket as so, struct as st, threading as th, json as js
        m = self.m
        srv = so.socket(); srv.bind(("127.0.0.1", 0)); srv.listen(1)
        port = srv.getsockname()[1]

        def frame(obj):
            d = js.dumps(obj).encode()
            h = bytes([0x81]) + (bytes([len(d)]) if len(d) < 126 else bytes([126]) + st.pack(">H", len(d)))
            return h + d

        def fake_ha():
            c, _ = srv.accept()
            req = b""
            while b"\r\n\r\n" not in req:
                req += c.recv(1024)
            c.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n\r\n")
            c.sendall(frame({"type": "auth_required"}))
            m["_ws_recv"](c)  # auth
            c.sendall(frame({"type": "auth_ok"}))
            m["_ws_recv"](c)  # subscribe
            c.sendall(frame({"type": "event", "event": {"data": {"entity_id": "climate.el_192_168_1_12_013001", "service": "set_temperature",
                                                                    "data": {"hvac_mode": "heat", "temperature": 22}, "name": "寝室"}}}))
            import time as t
            t.sleep(2)
            c.close()

        th.Thread(target=fake_ha, daemon=True).start()
        calls = []
        keep = dict(m["conf"]); real = (m["el_call"], m["ha_base_url"])
        try:
            m["conf"]["ha_token"] = "tok"
            m["ha_base_url"] = lambda: f"http://127.0.0.1:{port}"
            m["el_call"] = lambda eid, svc, data: calls.append((eid, svc, data))
            th.Thread(target=m["ha_ws_loop"], daemon=True).start()
            import time as t
            for _ in range(50):
                if calls:
                    break
                t.sleep(0.1)
            self.assertEqual(calls, [("climate.el_192_168_1_12_013001", "set_temperature", {"hvac_mode": "heat", "temperature": 22})])
        finally:
            m["el_call"], m["ha_base_url"] = real
            m["conf"].clear(); m["conf"].update(keep)
            srv.close()


class TestAdminByWebSocket(SolarTestBase):
    def test_current_user_is_admin_with_users_token(self):
        import socket as so, struct as st, threading as th, json as js
        m = self.m
        srv = so.socket(); srv.bind(("127.0.0.1", 0)); srv.listen(2)
        port = srv.getsockname()[1]
        seen = []

        def frame(obj):
            d = js.dumps(obj).encode()
            return bytes([0x81]) + (bytes([len(d)]) if len(d) < 126 else bytes([126]) + st.pack(">H", len(d))) + d

        def fake_ha():
            for admin in (True, False):
                c, _ = srv.accept()
                req = b""
                while b"\r\n\r\n" not in req:
                    req += c.recv(1)
                c.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n\r\n")
                c.sendall(frame({"type": "auth_required"}))
                seen.append(m["_ws_recv"](c).get("access_token"))
                c.sendall(frame({"type": "auth_ok"}))
                q = m["_ws_recv"](c)
                c.sendall(frame({"id": q["id"], "type": "result", "success": True, "result": {"name": "x", "is_admin": admin}}))
                c.close()
        th.Thread(target=fake_ha, daemon=True).start()
        keep = dict(m["conf"]); real = m["ha_base_url"]
        try:
            m["conf"]["ha_token"] = "server-key"
            m["ha_base_url"] = lambda: f"http://127.0.0.1:{port}"
            self.assertTrue(self.real_is_admin("users-token"))
            self.assertFalse(self.real_is_admin("users-token2"))
            self.assertEqual(seen, ["users-token", "users-token2"], "サーバーの鍵ではなく、その人のトークンで確かめる")
        finally:
            m["ha_base_url"] = real
            m["conf"].clear(); m["conf"].update(keep)
            srv.close()


class TestPrepCancel(SolarTestBase):
    def test_cancel_stops_and_blocks_today(self):
        m = self.m
        keep = dict(m["conf"]); real = (m["eco_auto"], m["eco_pause"])
        calls = []
        try:
            m["conf"].update(hot_auto=True, eco_ip="1.2.3.4", eco_eoj="026b01", prep_hour=17)
            m["eco_auto"] = lambda why: calls.append(("auto", why))
            m["eco_pause"] = lambda why: calls.append(("pause", why))
            now = datetime(2026, 11, 22, 16, 45)
            m["state"]["prep"] = {"date": now.date().isoformat(), "heating": True, "target": 300}
            m["state"]["night_stop"] = False
            m["prep_cancel"](now)
            self.assertEqual(calls[0][0], "auto")
            self.assertFalse(m["state"]["prep"]["heating"])
            # その日はもう沸かさない（お湯が少なくても）
            m["prep_tick"]({"remain": 50, "tank": 460, "heating": False, "can_manual": True}, now + timedelta(minutes=30))
            self.assertFalse(m["state"]["prep"]["heating"])
            self.assertIn("手でやめました", m["state"]["prep"]["status"])
            # 次の日は元どおり
            m["prep_tick"]({"remain": 400, "tank": 460, "heating": False, "can_manual": True}, now + timedelta(days=1))
            self.assertNotIn("cancelled", m["state"]["prep"])
        finally:
            m["eco_auto"], m["eco_pause"] = real
            m["conf"].clear(); m["conf"].update(keep)


class TestBathEarly(SolarTestBase):
    def test_bath_before_prep_is_deducted(self):
        m = self.m
        keep = dict(m["conf"])
        try:
            m["conf"].update(prep_hour=17, bath_early=True)
            m["state"].pop("bath", None)
            t = datetime(2026, 11, 23, 15, 50)
            m["bath_track"]({"remain": 400}, t, False)
            m["bath_track"]({"remain": 400}, t + timedelta(minutes=1), True)    # 湯はり開始
            m["state"]["eco"] = {"remain": 350}
            m["bath_track"]({"remain": 350}, t + timedelta(minutes=8), True)
            self.assertEqual(m["bath_early_liters"](t.date()), 50, "湯はりの途中も数える")
            m["bath_track"]({"remain": 300}, t + timedelta(minutes=15), False)  # 湯はり終わり
            m["state"]["eco"] = {"remain": 300}
            self.assertEqual(m["bath_early_liters"](t.date()), 100)
            self.assertEqual(m["state"]["bath"]["events"][0]["liters"], 100)
            # 夕方の時刻より後の湯はりは差し引かない（夕方から使う予想のうち）
            m["bath_track"]({"remain": 300}, t.replace(hour=19), True)
            m["bath_track"]({"remain": 200}, t.replace(hour=19, minute=15), False)
            self.assertEqual(m["bath_early_liters"](t.date()), 100)
            # 次の日は 0
            self.assertEqual(m["bath_early_liters"](t.date() + timedelta(days=1)), 0)
            # オフにすると差し引かない
            m["conf"]["bath_early"] = False
            self.assertEqual(m["bath_early_liters"](t.date()), 0)
        finally:
            m["conf"].clear(); m["conf"].update(keep)
            m["state"].pop("bath", None)

    def test_guess_when_status_unreadable(self):
        m = self.m
        keep = dict(m["conf"])
        try:
            m["conf"].update(prep_hour=17, bath_early=True)
            m["state"].pop("bath", None)
            t = datetime(2026, 11, 23, 16, 0)
            for i, r in enumerate([400, 380, 350, 320]):
                m["bath_track"]({"remain": r, "heating": False}, t + timedelta(minutes=5 * i), None)
            self.assertEqual(m["bath_early_liters"](t.date()), 80)
            # 沸かしている間の変化は数えない
            m["state"].pop("bath", None)
            for i, r in enumerate([400, 380, 350, 320]):
                m["bath_track"]({"remain": r, "heating": i == 1}, t + timedelta(minutes=5 * i), None)
            self.assertEqual(m["bath_early_liters"](t.date()), 0)
        finally:
            m["conf"].clear(); m["conf"].update(keep)
            m["state"].pop("bath", None)

    def test_evening_need_subtracts_bath(self):
        m = self.m
        d = date.today()
        keep = dict(m["conf"])
        try:
            m["conf"].update(prep_hour=17, hot_margin_l=50)
            real = m["predict_span"]
            m["predict_span"] = lambda d_, h0, h1: {"liters": 200, "p75": 200, "max": 250, "days": 7, "type": "平日"}
            m["state"]["bath"] = {"date": d.isoformat(), "early_l": 120, "events": []}
            n = m["evening_need"](d)
            self.assertEqual(n["predicted"], round(200 * m["learn_draw_ratio"]()["r"]) - 120)
            self.assertIn("湯はり", n["how"])
            m["state"]["bath"]["early_l"] = 999
            self.assertEqual(m["evening_need"](d)["predicted"], 0, "予想より多くは引かない")
        finally:
            m["predict_span"] = real
            m["conf"].clear(); m["conf"].update(keep)
            m["state"].pop("bath", None)


class TestHolidays(SolarTestBase):
    def test_holidays(self):
        m = self.m
        h = m["jp_holidays"](2026)
        for d in ["2026-01-01", "2026-01-12", "2026-03-20", "2026-05-06", "2026-09-21", "2026-09-22", "2026-09-23", "2026-11-23"]:
            self.assertIn(date.fromisoformat(d), h, d)
        self.assertNotIn(date(2026, 11, 24), h)
        self.assertEqual(m["hot_day_type"](date(2026, 11, 23)), "holiday")
        self.assertEqual(m["hot_day_type"](date(2026, 11, 24)), "weekday")
        # 料金表の一覧に無い年も計算でわかる
        self.assertTrue(m["is_jp_holiday"](date(2030, 1, 14)))

    def test_precond_skips_holiday(self):
        m = self.m
        rule = m["clean_precond"]([{"id": "h1", "entity": "climate.a", "time": "18:00", "temp": 26, "days": [0, 1, 2, 3, 4]}])[0]
        self.assertTrue(rule["holiday_skip"])
        self.assertFalse(m["clean_precond"]([{"entity": "climate.a", "time": "18:00"}])[0]["holiday_skip"])
        keep = dict(m["conf"])
        try:
            m["conf"]["precond_rules"] = [rule]
            m["precond_state"].clear()
            m["precond_tick"](datetime(2026, 11, 23, 17, 0), lambda x: self.fail("祝日に動かした"))
            self.assertIn("祝日", m["precond_state"]["h1"]["status"])
        finally:
            m["conf"].clear(); m["conf"].update(keep)


class TestAisegToHa(SolarTestBase):
    def test_publishes_realtime_circuits(self):
        m = self.m
        keep = dict(m["conf"])
        try:
            m["conf"].update(aiseg_url="http://192.168.1.216", ha_token="t", aiseg_to_ha=True)
            m["state"]["circuits_inst"] = {"洗面所 洗濯機": 2.0, "リビング": 150.0, "エコキュート": 0.0}
            m["energy"]["inst_names"] = ["洗面所 洗濯機", "リビング"]
            sent = []
            n = m["aiseg_to_ha"](1000.0, lambda eid, body: sent.append((eid, body)))
            self.assertEqual(n, 2, "いまの値が出ない回路（0W で一覧に無い）は送らない")
            eid, body = [x for x in sent if x[1]["attributes"]["circuit"] == "洗面所 洗濯機"][0]
            self.assertTrue(eid.startswith("sensor.hp_aiseg_"))
            self.assertEqual(eid, m["aiseg_sensor_id"]("洗面所 洗濯機"))
            self.assertEqual(body["state"], "2")
            self.assertEqual(body["attributes"]["unit_of_measurement"], "W")
            # 変わらなければ5分は送らない。3W 以上変われば送る
            sent.clear()
            m["state"]["circuits_inst"]["リビング"] = 151.0
            m["state"]["circuits_inst"]["洗面所 洗濯機"] = 900.0
            self.assertEqual(m["aiseg_to_ha"](1060.0, lambda eid, body: sent.append((eid, body))), 1)
            self.assertEqual(sent[0][1]["state"], "900")
            self.assertEqual(m["aiseg_to_ha"](1400.0, lambda eid, body: sent.append((eid, body))), 2)
            # オフなら送らない
            m["conf"]["aiseg_to_ha"] = False
            self.assertEqual(m["aiseg_to_ha"](2000.0, lambda eid, body: self.fail("送ってしまった")), 0)
        finally:
            m["conf"].clear(); m["conf"].update(keep)
            m["aiseg_ha_state"]["sent"].clear()


class TestCamera(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.mkdtemp()
        cls.m = load("homepanel-camera.py", {"CAMERA_DIR": cls.dir, "HOMEPANEL_HA_URL": "http://ha.test:8123"})
        cls.m["_ha_get_status"] = lambda path, tok: 200 if tok == "good" else 401

    def test_no_bypass(self):
        self.assertFalse(self.m["request_authorized"](FakeHandler({})))
        self.assertFalse(self.m["request_authorized"](FakeHandler({}, "/frame?token=good")))
        self.assertTrue(self.m["request_authorized"](FakeHandler({"Authorization": "Bearer good"})))

    def test_cam_dir_cannot_escape(self):
        p = self.m["cam_dir"]("../../etc")
        self.assertTrue(os.path.abspath(p).startswith(os.path.abspath(self.dir)))


if __name__ == "__main__":
    unittest.main()
