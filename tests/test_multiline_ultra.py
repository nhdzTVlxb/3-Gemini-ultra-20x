import io
import json
import os
import shutil
import subprocess
import threading
import types
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import multiline_ultra as mu
import plan_a_device as device

BASE = "g1.30gb"
GMAIL = "g1.workspace_addon"
ULTRA = "g1.ai.pro"


def phase(micros, period="P1M"):
    return {"micros": str(micros), "period": period, "cycles": 1, "formatted": str(micros)}


def offer(product, offer_id, token, phases):
    return {"product": product, "id": offer_id, "token": token, "phases": phases}


def purchase(products, token, when=100):
    return {
        "products": list(products),
        "purchaseToken": token,
        "purchaseTime": when,
        "purchaseState": 1,
    }


def state_for(stage, products, token):
    state = mu.StateStore.empty()
    state.update({
        "last_stage": stage,
        "products": list(products),
        "latest_token": token,
        "offer_tokens": {BASE: "base-offer", GMAIL: "gmail-offer", ULTRA: "ultra-offer"},
    })
    return state


def build_message(stage, offers, state):
    try:
        return mu.build_launch_message(stage, offers, state)
    except (TypeError, mu.OfferSelectionError) as exc:
        raise AssertionError("build_launch_message rejected the fixed Plan A input: %s" % exc) from exc


class FakeBridge:
    def __init__(self, offers):
        self.offers = list(offers)
        self.stages = []
        self.queries = []

    def query(self, products):
        self.queries.append(list(products))
        return list(self.offers)

    def launch(self, message):
        self.stages.append(message["stage"])
        return {"code": 0, "message": ""}

    def verify(self):
        if not self.stages:
            return []
        shapes = {
            mu.STAGE_INITIAL: ([BASE, GMAIL], "p0"),
            mu.STAGE_ADD_ULTRA: ([BASE, ULTRA], "p1"),
            mu.STAGE_STRIP_BASE: ([ULTRA], "p2"),
        }
        products, token = shapes[self.stages[-1]]
        return [purchase(products, token, 100 + len(self.stages))]


class FakeDevice:
    MODULE_REMOTE = "/data/local/tmp/module_910.apk"

    def __init__(self):
        self.default_installs = 0
        self.pushes = []

    def ensure_module_apk(self):
        self.default_installs += 1

    def sh(self, *args, **kwargs):
        self.pushes.append((args, kwargs))
        return ""


class PlanATests(unittest.TestCase):
    def setUp(self):
        self.offers = [
            offer(BASE, "regular", "base-regular", [phase(13000)]),
            offer(GMAIL, "regular", "gmail-regular", [phase(29000)]),
            offer(ULTRA, "regular", "ultra-regular", [phase(3200000)]),
        ]

    def test_device_proxy_comes_from_local_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "proxy.json"
            config.write_text(json.dumps({
                "device_http_proxy": {"host": "172.20.10.4", "port": 2088},
            }), encoding="utf-8")
            with patch.object(device, "PROXY_CONFIG", config), patch.dict(
                os.environ,
                {"PLAN_A_HTTP_PROXY_HOST": "", "PLAN_A_HTTP_PROXY_PORT": ""},
            ):
                self.assertEqual(device.configured_http_proxy(), "172.20.10.4:2088")

    def test_initial_builds_30gb_and_gmail_order(self):
        message = build_message(mu.STAGE_INITIAL, self.offers, mu.StateStore.empty())
        self.assertEqual(message["oldToken"], "")
        self.assertEqual(message["items"], [
            {"product": BASE, "offerToken": "base-regular", "keep": False},
            {"product": GMAIL, "offerToken": "gmail-regular", "keep": False},
        ])
        self.assertEqual(message["expectedProducts"], [BASE, GMAIL])

    def test_add_ultra_keeps_30gb_and_replaces_gmail(self):
        state = state_for(mu.STAGE_INITIAL, [BASE, GMAIL], "p0")
        message = build_message(mu.STAGE_ADD_ULTRA, self.offers, state)
        self.assertEqual(message["oldToken"], "p0")
        self.assertEqual(message["items"], [
            {"product": BASE, "offerToken": "base-offer", "keep": True},
            {"product": ULTRA, "offerToken": "ultra-regular", "keep": False,
             "replaceFrom": GMAIL, "replacementMode": 3},
        ])
        self.assertNotIn("replacementMode", message)

    def test_strip_base_and_auto_leave_only_ultra(self):
        state = state_for(mu.STAGE_ADD_ULTRA, [BASE, ULTRA], "p1")
        message = build_message(mu.STAGE_STRIP_BASE, self.offers, state)
        self.assertEqual(message["oldToken"], "p1")
        self.assertEqual(message["items"], [
            {"product": ULTRA, "offerToken": "ultra-offer", "keep": True},
        ])
        self.assertNotIn("replacementMode", message)
        self.assertEqual(message["expectedProducts"], [ULTRA])
        self.assertEqual(
            mu.auto_stages(),
            [mu.STAGE_INITIAL, mu.STAGE_ADD_ULTRA, mu.STAGE_STRIP_BASE],
        )

    def test_invalid_resume_state_stops_before_query(self):
        bridge = FakeBridge(self.offers)
        with tempfile.TemporaryDirectory() as tmp:
            store = mu.StateStore(Path(tmp) / "state.json")
            store.save(state_for(mu.STAGE_INITIAL, [BASE, GMAIL], "p0"))
            try:
                controller = mu.StageController(bridge, store, confirm=lambda _message: True)
            except TypeError as exc:
                self.fail("StageController must use the fixed Plan A signature: %s" % exc)
            with self.assertRaises(mu.StateError):
                controller.run(mu.STAGE_STRIP_BASE)
            self.assertEqual(bridge.queries, [])
            self.assertEqual(bridge.stages, [])

    def test_purchase_must_be_new_and_exact_shape(self):
        combined = purchase([BASE, ULTRA], "p1", 200)
        ultra_only = purchase([ULTRA], "p2", 300)
        existing_initial = purchase([BASE, GMAIL], "existing", 100)
        self.assertIsNone(mu.select_stage_purchase([combined], {ULTRA}, "p0"))
        self.assertIsNone(mu.select_stage_purchase(
            [existing_initial], {BASE, GMAIL}, {"existing"},
        ))
        self.assertEqual(
            mu.select_stage_purchase([combined, ultra_only], {ULTRA}, "p1")["purchaseToken"],
            "p2",
        )
        deferred = getattr(mu, "select_deferred_strip_purchase", None)
        self.assertIsNotNone(deferred, "deferred strip-base must accept a confirmed plan change")
        self.assertEqual(deferred([combined], "p1")["purchaseToken"], "p1")
        self.assertEqual(deferred([ultra_only], "p1")["purchaseToken"], "p2")

    def test_library_json_maps_products_and_purchased_state(self):
        parser = getattr(mu, "library_row_to_purchase", None)
        self.assertIsNotNone(parser, "library JSON parser must exist")
        raw = json.dumps({
            "productIds": [BASE, ULTRA],
            "purchaseToken": "db-token",
            "purchaseTime": 123456,
            "purchaseState": 0,
            "orderId": "SOP.test",
        })
        self.assertEqual(parser(raw), {
            "products": [BASE, ULTRA],
            "purchaseToken": "db-token",
            "purchaseTime": 123456,
            "purchaseState": 1,
            "orderId": "SOP.test",
        })

    def test_frida_event_arriving_before_wait_is_not_lost(self):
        bridge = mu.FridaBridge(timeout=0)
        bridge._on_message({"type": "send", "payload": {"ev": "ready"}}, None)
        try:
            payload = bridge._wait("ready")
        except mu.StateError as exc:
            self.fail("an event received before _wait must not time out: %s" % exc)
        self.assertEqual(payload["ev"], "ready")

    def test_controller_runs_three_stages_and_saves_latest_token(self):
        bridge = FakeBridge(self.offers)
        with tempfile.TemporaryDirectory() as tmp:
            store = mu.StateStore(Path(tmp) / "state.json")
            try:
                controller = mu.StageController(bridge, store, confirm=lambda _message: True)
            except TypeError as exc:
                self.fail("StageController must use the fixed Plan A signature: %s" % exc)
            controller.run_auto()
            self.assertEqual(
                bridge.stages,
                [mu.STAGE_INITIAL, mu.STAGE_ADD_ULTRA, mu.STAGE_STRIP_BASE],
            )
            state = store.load()
            self.assertEqual(state["latest_token"], "p2")
            self.assertEqual(state["products"], [ULTRA])
            self.assertEqual(len(state["history"]), 3)

    def test_billing_module_requires_local_apk_and_pushes_it(self):
        device = FakeDevice()
        with self.assertRaises(mu.StateError):
            mu.ensure_billing_module(device, device.MODULE_REMOTE, "")
        self.assertEqual(device.default_installs, 0)
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "module_910.apk"
            source.write_bytes(b"apk")
            mu.ensure_billing_module(device, device.MODULE_REMOTE, str(source))
            self.assertEqual(device.pushes, [
                (("push", str(source), device.MODULE_REMOTE), {"timeout": 120, "check": True}),
            ])
        with self.assertRaises(mu.StateError):
            mu.ensure_billing_module(device, device.MODULE_REMOTE, "missing.apk")

    def test_manual_confirm_covers_all_plan_a_stages(self):
        expected = {
            mu.STAGE_INITIAL: ("今日应付", "后续总价"),
            mu.STAGE_ADD_ULTRA: ("保留 30GB", "替换 Gmail", "Ultra 立即生效", "首次合单扣款日期"),
            mu.STAGE_STRIP_BASE: ("移除 30GB", "只保留 Ultra"),
        }
        for stage, phrases in expected.items():
            with self.subTest(stage=stage):
                message = {"stage": stage, "items": []}
                output = io.StringIO()
                with patch("builtins.input", return_value="n"):
                    with redirect_stdout(output):
                        confirmed = mu.manual_confirm(message)
                self.assertFalse(confirmed)
                for phrase in phrases:
                    self.assertIn(phrase, output.getvalue())
                self.assertNotIn("每项 $0 试用", output.getvalue())


class BillingDiagnosticsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.log_path = Path(self.tmp.name) / "billing.jsonl"
        self.offers = [
            offer(BASE, "regular", "base-regular", [phase(890000)]),
            offer(GMAIL, "regular", "gmail-regular", [phase(2000000)]),
            offer(ULTRA, "regular", "ultra-regular", [phase(199990000)]),
        ]

    def bridge(self, **kwargs):
        return mu.FridaBridge(diagnostic_path=self.log_path,
                              diagnostic_context="test-account.json", **kwargs)

    @staticmethod
    def emit(bridge, event="purchase_cb", code=5, message="invalid replacement", **extra):
        bridge._on_message({"type": "send", "payload": {
            "ev": event, "code": code, "message": message, **extra,
        }}, None)

    def test_diagnostic_records_safe_fields_and_redacts_secrets(self):
        bridge = self.bridge()
        bridge._active_stage = mu.STAGE_ADD_ULTRA
        bridge._attempt_id = "attempt-test"
        message = ('invalid replacement purchaseToken="purchase-secret" '
                   "offerToken='offer-secret' oldToken=old-secret "
                   'email=person@example.invalid card=\u200e4111 1111-1111 1111\u200e '
                   'cvv=123 amount=US$199.99 ' + 'A' * 90)
        output = io.StringIO()
        with redirect_stdout(output):
            self.emit(bridge, message=message, subResponseCode=91,
                      purchaseToken="ignored-top-level-secret",
                      offers=[{"token": "ignored-offer-secret"}])
        contents = self.log_path.read_text()
        row = json.loads(contents)
        self.assertEqual(row["event"], "purchase_cb")
        self.assertEqual(row["code"], 5)
        self.assertEqual(row["subResponseCode"], 91)
        self.assertEqual(row["attempt_id"], "attempt-test")
        self.assertEqual(row["stage"], mu.STAGE_ADD_ULTRA)
        self.assertEqual(row["state_file"], "test-account.json")
        self.assertIn("invalid replacement", row["debugMessage"])
        self.assertIn("US$199.99", row["debugMessage"])
        for secret in ("purchase-secret", "offer-secret", "old-secret",
                       "person@example.invalid", "4111", "cvv=123", "A" * 90,
                       "ignored-top-level-secret", "ignored-offer-secret"):
            self.assertNotIn(secret, contents)
            self.assertNotIn(secret, output.getvalue())
        if os.name != "nt":
            self.assertEqual(self.log_path.stat().st_mode & 0o777, 0o600)

    def test_frida_launcher_does_not_consume_confirmation_input(self):
        read_fd, write_fd = os.pipe()
        os.write(write_fd, b"y\n")
        os.close(write_fd)
        child = None
        real_popen = subprocess.Popen
        with os.fdopen(read_fd, "r", encoding="utf-8") as reader:
            def fake_adb(_command, **kwargs):
                # Model inherited console input if the launcher omits stdin.
                kwargs.setdefault("stdin", reader)
                code = "import sys; data=sys.stdin.buffer.read(2); raise SystemExit(0 if data == b'' else 7)"
                return real_popen([mu.sys.executable, "-c", code], **kwargs)
            def fake_shell(*args, **_kwargs):
                command = str(args[1]) if len(args) > 1 else ""
                return "LISTEN :27042" if command.startswith("ss ") else "exists"
            try:
                with patch.dict(mu.sys.modules, {"frida": types.SimpleNamespace(__version__="16.7.19")}), \
                     patch.object(device, "ADB", "fake-adb"), \
                     patch.object(device, "SERIAL", "test-device"), \
                     patch.object(device, "FRIDA_PROCESS", None), \
                     patch.object(device, "stop_frida_server"), \
                     patch.object(device, "sh", side_effect=fake_shell), \
                     patch.object(device.subprocess, "Popen", side_effect=fake_adb), \
                     redirect_stdout(io.StringIO()):
                    device.ensure_frida_server()
                    child = device.FRIDA_PROCESS
                    self.assertEqual(child.wait(timeout=5), 0)
                    self.assertEqual(reader.readline(), "y\n")
            finally:
                if child is not None and child.poll() is None:
                    child.kill()
                    child.wait(timeout=5)

    def test_ready_and_offers_do_not_create_a_log(self):
        bridge = self.bridge()
        bridge._on_message({"type": "send", "payload": {"ev": "ready"}}, None)
        bridge._on_message({"type": "send", "payload": {
            "ev": "offers", "rows": [{"token": "private-offer"}],
        }}, None)
        self.assertFalse(self.log_path.exists())
        self.assertEqual(bridge._wait("ready")["ev"], "ready")

    def test_purchase_failure_received_before_wait_is_not_lost(self):
        bridge = self.bridge(timeout=0)
        with redirect_stdout(io.StringIO()):
            self.emit(bridge, subResponseCode=71)
        with self.assertRaises(mu.BillingFlowError) as failure:
            bridge._wait("launched")
        self.assertEqual(failure.exception.code, 5)
        self.assertEqual(failure.exception.sub_response_code, 71)

    def test_failure_is_sticky_until_a_new_launch(self):
        bridge = self.bridge()
        with redirect_stdout(io.StringIO()):
            self.emit(bridge)
            self.emit(bridge, code=0, message="")
        with self.assertRaises(mu.BillingFlowError):
            bridge.raise_if_purchase_failed()
        bridge.script = types.SimpleNamespace(post=lambda _command: self.emit(
            bridge, event="launched", code=0, message=""))
        with redirect_stdout(io.StringIO()):
            result = bridge.launch({"stage": mu.STAGE_ADD_ULTRA})
        self.assertEqual(result["code"], 0)
        bridge.raise_if_purchase_failed()

    def test_failure_wakes_a_thread_waiting_for_launch(self):
        bridge = self.bridge(timeout=2)
        entered = threading.Event()
        results = []
        def waiter():
            entered.set()
            try:
                bridge._wait("launched")
            except Exception as exc:
                results.append(exc)
        worker = threading.Thread(target=waiter)
        worker.start()
        try:
            self.assertTrue(entered.wait(1))
            with redirect_stdout(io.StringIO()):
                self.emit(bridge)
            worker.join(1)
            self.assertFalse(worker.is_alive())
            self.assertEqual(len(results), 1)
            self.assertIsInstance(results[0], mu.BillingFlowError)
        finally:
            worker.join(3)

    def test_failure_is_published_before_slow_logging(self):
        bridge = self.bridge()
        logging_started = threading.Event()
        release_logging = threading.Event()
        def slow_log(*_args, **_kwargs):
            logging_started.set()
            release_logging.wait(2)
        worker = threading.Thread(target=lambda: self.emit(bridge))
        with patch.object(bridge, "_record_diagnostic", side_effect=slow_log):
            worker.start()
            try:
                self.assertTrue(logging_started.wait(1))
                with self.assertRaises(mu.BillingFlowError):
                    bridge.raise_if_purchase_failed()
            finally:
                release_logging.set()
                worker.join(3)
        self.assertFalse(worker.is_alive())

    def test_log_write_failure_does_not_hide_the_billing_error(self):
        self.log_path.mkdir()
        bridge = self.bridge()
        with redirect_stdout(io.StringIO()):
            self.emit(bridge)
        with self.assertRaises(mu.BillingFlowError):
            bridge.raise_if_purchase_failed()

    @unittest.skipIf(os.name == "nt", "POSIX pipe input test")
    def test_waiting_for_manual_input_is_interrupted_without_enter(self):
        bridge = self.bridge()
        read_fd, write_fd = os.pipe()
        reader = os.fdopen(read_fd, "r", encoding="utf-8")
        trigger = threading.Timer(0.03, lambda: self.emit(bridge))
        try:
            with patch.object(mu.sys, "stdin", reader), redirect_stdout(io.StringIO()):
                trigger.start()
                with self.assertRaises(mu.BillingFlowError):
                    mu.manual_confirm({"stage": mu.STAGE_ADD_ULTRA, "items": []},
                                      failure_check=bridge.raise_if_purchase_failed)
        finally:
            trigger.join(2)
            os.close(write_fd)
            reader.close()
        self.assertFalse(trigger.is_alive())

    @unittest.skipIf(os.name == "nt", "POSIX pipe input test")
    def test_multiple_pasted_answers_are_not_prefetched_or_lost(self):
        read_fd, write_fd = os.pipe()
        os.write(write_fd, b"y\nn\n")
        os.close(write_fd)
        with os.fdopen(read_fd, "r", encoding="utf-8") as reader:
            with patch.object(mu.sys, "stdin", reader), redirect_stdout(io.StringIO()):
                self.assertEqual(mu.guarded_input("", lambda: None), "y")
                self.assertEqual(mu.guarded_input("", lambda: None), "n")
                with self.assertRaises(EOFError):
                    mu.guarded_input("", lambda: None)

    def test_guarded_input_rejects_an_unsupported_stream(self):
        with patch.object(mu.sys, "stdin", io.StringIO("y\n")), redirect_stdout(io.StringIO()):
            with self.assertRaises(mu.StateError):
                mu.guarded_input("", lambda: None)

    def test_success_callback_still_requires_explicit_user_confirmation(self):
        bridge = self.bridge()
        with redirect_stdout(io.StringIO()):
            self.emit(bridge, code=0, message="")
            with patch.object(mu, "guarded_input", return_value="n") as prompt:
                confirmed = mu.manual_confirm({"stage": mu.STAGE_ADD_ULTRA, "items": []},
                                              failure_check=bridge.raise_if_purchase_failed)
        self.assertFalse(confirmed)
        prompt.assert_called_once()

    def test_error_arriving_with_yes_answer_takes_priority(self):
        bridge = self.bridge()
        def answer(*_args):
            self.emit(bridge)
            return "y"
        with redirect_stdout(io.StringIO()), patch.object(mu, "guarded_input", side_effect=answer):
            with self.assertRaises(mu.BillingFlowError):
                mu.manual_confirm({"stage": mu.STAGE_ADD_ULTRA, "items": []},
                                  failure_check=bridge.raise_if_purchase_failed)

    def test_error_during_confirmation_does_not_change_saved_state(self):
        guard = self.bridge()
        class GuardedBridge(FakeBridge):
            def raise_if_purchase_failed(self):
                guard.raise_if_purchase_failed()
        bridge = GuardedBridge(self.offers)
        store = mu.StateStore(Path(self.tmp.name) / "state.json")
        store.save(state_for(mu.STAGE_INITIAL, [BASE, GMAIL], "p0"))
        original = store.path.read_bytes()
        def confirm(_message):
            self.emit(guard)
            return True
        with redirect_stdout(io.StringIO()):
            with self.assertRaises(mu.BillingFlowError):
                mu.StageController(bridge, store, confirm).run(mu.STAGE_ADD_ULTRA)
        self.assertEqual(store.path.read_bytes(), original)

    def test_error_during_verification_does_not_change_saved_state(self):
        guard = self.bridge()
        outer = self
        class GuardedBridge(FakeBridge):
            def raise_if_purchase_failed(self):
                guard.raise_if_purchase_failed()
            def verify(self):
                result = super().verify()
                if self.stages:
                    outer.emit(guard)
                return result
        bridge = GuardedBridge(self.offers)
        store = mu.StateStore(Path(self.tmp.name) / "state.json")
        store.save(state_for(mu.STAGE_INITIAL, [BASE, GMAIL], "p0"))
        original = store.path.read_bytes()
        with redirect_stdout(io.StringIO()):
            with self.assertRaises(mu.BillingFlowError):
                mu.StageController(bridge, store, lambda _message: True).run(mu.STAGE_ADD_ULTRA)
        self.assertEqual(store.path.read_bytes(), original)

    def test_windows_console_handles_backspace_and_extended_keys(self):
        keys = iter(["\xe0", "K", "x", "\b", "y", "e", "s", "\r"])
        console = types.SimpleNamespace(kbhit=lambda: True, getwch=lambda: next(keys))
        with redirect_stdout(io.StringIO()):
            self.assertEqual(mu._read_windows_console(lambda: None, console=console), "yes")

    def test_windows_console_preserves_interrupt_and_eof(self):
        for key, error in [("\x03", KeyboardInterrupt), ("\x1a", EOFError)]:
            with self.subTest(key=key):
                console = types.SimpleNamespace(kbhit=lambda: True, getwch=lambda: key)
                with self.assertRaises(error):
                    mu._read_windows_console(lambda: None, console=console)

    def test_snake_case_sensitive_fields_are_redacted(self):
        text = ("purchase_token=short-secret offer_token=short-offer "
                "old_purchase_token=short-old old_token=short-previous "
                "security_code=456 card_number='4111 1111 1111 1111' "
                "cardholder_name='Example Person'")
        safe = mu.sanitize_debug_message(text)
        for secret in ("short-secret", "short-offer", "short-old", "short-previous",
                       "456", "4111", "Example Person"):
            self.assertNotIn(secret, safe)

    def test_malformed_error_codes_cannot_echo_sensitive_values(self):
        problem = mu.BillingFlowError({"code": "person@example.invalid",
                                       "subResponseCode": "purchase_token=short-secret",
                                       "message": "invalid request"})
        self.assertIsNone(problem.code)
        self.assertIsNone(problem.sub_response_code)
        self.assertNotIn("person@example.invalid", str(problem))
        self.assertNotIn("short-secret", str(problem))
        bridge = self.bridge()
        with redirect_stdout(io.StringIO()):
            self.emit(bridge, code="4111111111111111", subResponseCode="4111111111111111")
        self.assertNotIn("4111111111111111", self.log_path.read_text())
        with self.assertRaises(mu.BillingFlowError) as result:
            bridge.raise_if_purchase_failed()
        self.assertNotIn("4111111111111111", str(result.exception))

    @unittest.skipUnless(shutil.which("node"), "Node.js is optional for the SDK-result helper check")
    def test_javascript_result_helper_allows_a_missing_optional_getter(self):
        prefix = mu.FRIDA_JS.split("function getActivity()", 1)[0]
        js = prefix + """
var plain = {getResponseCode:function(){return 5;},getDebugMessage:function(){return "invalid request";}};
var detailed = {getResponseCode:function(){return 5;},getDebugMessage:function(){return "invalid request";},getOnPurchasesUpdatedSubResponseCode:function(){return 87;}};
console.log(JSON.stringify([billingResultPayload("purchase_cb", plain), billingResultPayload("purchase_cb", detailed)]));
"""
        result = subprocess.run([shutil.which("node"), "-e", js],
                                capture_output=True, text=True, timeout=10, check=True)
        rows = json.loads(result.stdout)
        self.assertEqual(rows[0]["code"], 5)
        self.assertNotIn("subResponseCode", rows[0])
        self.assertEqual(rows[1]["subResponseCode"], 87)


if __name__ == "__main__":
    unittest.main()
