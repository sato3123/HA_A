package jp.home.panel

import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class RemoteInfoTest {
    private val json = """{"at": 1000, "devices": {
        "climate.el_192_168_1_12_013001": {"name": "寝室", "online": true, "p": {"80": "30", "B0": "43", "B3": "16"}},
        "light.living": {"name": "x", "online": true, "p": {}}},
        "eco": {"online": true, "remain": 300}, "results": [{"req": "a1", "ok": true, "msg": ""}, {"req": "a2", "ok": false, "msg": "だめ"}]}"""

    @Test fun parsesStateAndResults() {
        val r = RemoteInfo.parse(JSONObject(json), now = 1_000_000L + 60_000)
        assertEquals(1, r.devices.size)
        val e = r.devices[0].toEntity()
        assertEquals("climate.el_192_168_1_12_013001", e.entityId)
        assertEquals("heat", e.state)
        assertEquals(22, e.attributes.getInt("temperature"))
        assertEquals("", r.results["a1"])
        assertEquals("だめ", r.results["a2"])
        assertEquals(300, r.eco!!.getInt("remain"))
    }

    @Test fun oldStateIsUnavailable() {
        val r = RemoteInfo.parse(JSONObject(json), now = 1_000_000L + 30 * 60_000)
        assertEquals("unavailable", r.devices[0].toEntity().state)
    }

    @Test fun confirmsOnlyWhenStarting() {
        val none = JSONObject()
        assertTrue(remoteNeedsConfirm("turn_on", none, false))
        assertFalse(remoteNeedsConfirm("turn_off", none, true))
        assertTrue(remoteNeedsConfirm("set_hvac_mode", JSONObject().put("hvac_mode", "heat"), false))
        assertFalse(remoteNeedsConfirm("set_hvac_mode", JSONObject().put("hvac_mode", "off"), true))
        assertTrue(remoteNeedsConfirm("open_cover", none, false))
        assertFalse(remoteNeedsConfirm("close_cover", none, true))
        assertFalse(remoteNeedsConfirm("set_temperature", JSONObject().put("temperature", 24), true))
    }
}
