import unittest
from simulator.mock_locker import (
    BAD_PIN_LOCKOUT_S,
    OVERHEAT_THRESHOLD_C,
    TCRT_THRESHOLD_U16,
    CloudinaryUploader,
    KioskStateMachine,
    _encode_solid_vga_jpeg,
)


class FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class TestKioskStateMachineV7(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = FakeClock()
        self.sm = KioskStateMachine(
            kiosk_id="kiosk-test",
            uploader=CloudinaryUploader(cloud_name="", upload_preset="smart_locker"),
            clock=self.clock,
        )

    def _reserve_box1(self, flat: str = "4B", passcode: str = "2580", perishable: bool = True) -> dict:
        res = self.sm.handle_command(
            {
                "cmd_id": "c1",
                "client_id": "web-abc",
                "action": "RESERVE",
                "box_id": 1,
                "flat_no": flat,
                "passcode": passcode,
                "perishable": perishable,
            }
        )
        self.assertTrue(res["response"]["ok"])
        return res["response"]["booking"]

    def test_reserve_generates_pins_and_redacts_public_state(self) -> None:
        booking = self._reserve_box1()
        self.assertEqual(len(booking["drop_pin"]), 6)
        self.assertEqual(len(booking["pickup_pin"]), 6)
        self.assertNotEqual(booking["drop_pin"], booking["pickup_pin"])
        self.assertFalse(booking["drop_pin_used"])

        pub = self.sm.to_public_state()
        box1 = pub["boxes"]["1"]
        self.assertEqual(box1["status"], "RESERVED")
        self.assertEqual(box1["flat_no"], "4B")
        self.assertEqual(box1["photo_count"], 0)
        pub_str = str(pub)
        self.assertNotIn(booking["drop_pin"], pub_str)
        self.assertNotIn(booking["pickup_pin"], pub_str)
        self.assertNotIn("2580", pub_str)
        self.assertNotIn("drop_photo_url", pub_str)

    def test_auth_drawer_and_cancel_reserve(self) -> None:
        booking = self._reserve_box1()

        bad = self.sm.handle_command(
            {"cmd_id": "c2", "client_id": "web-2", "action": "AUTH_DRAWER", "flat_no": "4B", "passcode": "0000"}
        )
        self.assertFalse(bad["response"]["ok"])

        good = self.sm.handle_command(
            {"cmd_id": "c3", "client_id": "web-2", "action": "AUTH_DRAWER", "flat_no": "4b", "passcode": "2580"}
        )
        self.assertTrue(good["response"]["ok"])
        self.assertEqual(good["response"]["booking"]["drop_pin"], booking["drop_pin"])

        cancel = self.sm.handle_command(
            {
                "cmd_id": "c4",
                "client_id": "web-2",
                "action": "CANCEL_RESERVE",
                "box_id": 1,
                "flat_no": "4B",
                "passcode": "2580",
            }
        )
        self.assertTrue(cancel["response"]["ok"])
        self.assertEqual(self.sm.boxes[1].status, "AVAILABLE")

    def test_tcrt5000_u16_empty_drop_rejected_then_valid_drop_and_pickup(self) -> None:
        booking = self._reserve_box1()
        drop_pin = booking["drop_pin"]
        pickup_pin = booking["pickup_pin"]

        # 1. Empty drop fraud attempt (ADC high ~58000 > 30000)
        unlock = self.sm.submit_keypad_pin(drop_pin)
        self.assertTrue(unlock["ok"])
        self.assertEqual(self.sm.boxes[1].servo_angle, 90)
        self.sm.set_door_open(1, True)
        self.sm.set_parcel_present(1, False, adc_override=58500)
        self.assertFalse(self.sm.boxes[1].parcel_present)
        close_empty = self.sm.set_door_open(1, False)
        self.assertEqual(close_empty["events"][0]["type"], "EMPTY_DROP_REJECTED")
        self.assertEqual(self.sm.boxes[1].status, "RESERVED")
        self.assertEqual(self.sm.boxes[1].servo_angle, 0)
        self.assertFalse(self.sm.boxes[1].booking.drop_pin_used)

        # 2. Valid parcel drop (ADC low ~14000 <= 30000)
        self.assertTrue(self.sm.submit_keypad_pin(drop_pin)["ok"])
        self.sm.set_door_open(1, True)
        self.sm.set_parcel_present(1, True, adc_override=14000)
        self.assertTrue(self.sm.boxes[1].parcel_present)
        self.assertLessEqual(self.sm.boxes[1].adc_raw, TCRT_THRESHOLD_U16)

        close_valid = self.sm.set_door_open(1, False)
        self.assertEqual(close_valid["events"][0]["type"], "PARCEL_DROPPED")
        self.assertEqual(len(close_valid["media"]), 1)
        self.assertEqual(close_valid["media"][0]["kind"], "DROP_OFF")
        self.assertEqual(self.sm.boxes[1].status, "OCCUPIED")
        self.assertIsNone(self.sm.boxes[1].booking.drop_pin)
        self.assertTrue(self.sm.boxes[1].booking.drop_pin_used)

        # Old drop_pin must no longer unlock
        self.assertFalse(self.sm.submit_keypad_pin(drop_pin)["ok"])

        # 3. Resident pickup with pickup_pin
        self.assertTrue(self.sm.submit_keypad_pin(pickup_pin)["ok"])
        self.sm.set_door_open(1, True)
        self.sm.set_parcel_present(1, False, adc_override=58000)
        close_pickup = self.sm.set_door_open(1, False)
        self.assertEqual(close_pickup["events"][0]["type"], "PICKUP_COMPLETED")
        self.assertEqual(close_pickup["media"][0]["kind"], "PICKUP")
        self.assertEqual(self.sm.boxes[1].status, "AVAILABLE")
        self.assertIsNone(self.sm.boxes[1].booking)

    def test_bad_pin_lockout_30s_and_intruder_photo(self) -> None:
        self._reserve_box1()
        r1 = self.sm.submit_keypad_pin("000000")
        r2 = self.sm.submit_keypad_pin("111111")
        self.assertEqual(r1["code"], "BAD_PIN_ATTEMPT")
        self.assertEqual(r2["code"], "BAD_PIN_ATTEMPT")

        r3 = self.sm.submit_keypad_pin("222222")
        self.assertEqual(r3["code"], "BAD_PIN_LOCKOUT")
        self.assertTrue(self.sm.keypad_locked)
        self.assertEqual(self.sm.keypad_lockout_remaining_s, int(BAD_PIN_LOCKOUT_S))
        self.assertEqual(r3["media"][0]["kind"], "BAD_PIN")
        self.assertEqual(self.sm.to_public_state()["boxes"]["1"]["photo_count"], 1)

        # Rejects even valid PIN while locked out
        valid_pin = self.sm.boxes[1].booking.drop_pin
        blocked = self.sm.submit_keypad_pin(valid_pin)
        self.assertEqual(blocked["code"], "BAD_PIN_LOCKOUT")

        # After 30s, keypad unlocks
        self.clock.advance(31.0)
        self.sm.tick_10s(drift=False)
        self.assertFalse(self.sm.keypad_locked)
        self.assertTrue(self.sm.submit_keypad_pin(valid_pin)["ok"])

    def test_forced_open_tamper_and_overheat(self) -> None:
        # Forced open while SG90 is 0 deg
        tamper = self.sm.set_door_open(2, True)
        self.assertEqual(tamper["events"][0]["type"], "FORCED_OPEN_TAMPER")
        self.assertEqual(tamper["media"][0]["kind"], "TAMPER")
        self.assertTrue(self.sm.boxes[2].tamper_alert)

        # Cannot clear tamper while door open
        deny = self.sm.handle_command({"cmd_id": "c5", "client_id": "w1", "action": "CLEAR_ALERT", "box_id": 2})
        self.assertFalse(deny["response"]["ok"])

        self.sm.set_door_open(2, False)
        ok_clear = self.sm.handle_command({"cmd_id": "c6", "client_id": "w1", "action": "CLEAR_ALERT", "box_id": 2})
        self.assertTrue(ok_clear["response"]["ok"])
        self.assertFalse(self.sm.boxes[2].tamper_alert)

        # DS18B20 Overheat >= 32.0 C
        hot = self.sm.set_temperature(OVERHEAT_THRESHOLD_C)
        self.assertTrue(self.sm.overheat_alert)
        self.assertEqual(hot["events"][0]["type"], "OVERHEAT_ALERT")

        cool = self.sm.set_temperature(25.0)
        self.assertFalse(self.sm.overheat_alert)
        self.assertEqual(cool["events"][0]["type"], "OVERHEAT_CLEARED")

    def test_vga_jpeg_generator_produces_valid_jfif_markers(self) -> None:
        jpg = _encode_solid_vga_jpeg(22, 163, 74, 640, 480)
        self.assertTrue(jpg.startswith(b"\xFF\xD8\xFF\xE0"))
        self.assertTrue(jpg.endswith(b"\xFF\xD9"))
        self.assertGreater(len(jpg), 1000)


if __name__ == "__main__":
    unittest.main()
