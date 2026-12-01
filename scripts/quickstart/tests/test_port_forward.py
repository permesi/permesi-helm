#!/usr/bin/env python3
"""Process-level edge cases for owned forwarding readiness (no Kubernetes required)."""
import importlib.util
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location('verify_runtime', Path(__file__).resolve().parents[1] / 'verify-runtime.py')
runtime = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runtime)


class PortForwardTests(unittest.TestCase):
    def child(self, source):
        return [sys.executable, '-u', '-c', source]

    def test_mailpit_opens_a_fresh_forward_after_transient_disconnect(self):
        target = 'pod/capture-123'
        with patch.object(runtime, 'PortForward', autospec=True) as forward, \
             patch.object(runtime, 'capture_leaf', side_effect=[runtime.ssl.SSLEOFError(), {'serialNumber': '02'}]), \
             patch.object(runtime.time, 'sleep'):
            self.assertEqual(runtime.capture_pod_leaf(['kubectl'], target, 1025, object(), 'mailpit', True),
                             {'serialNumber': '02'})
            self.assertEqual(forward.call_count, 2)
            self.assertTrue(all(call.args[:3] == (['kubectl'], target, 1025) for call in forward.call_args_list))
            self.assertEqual(forward.return_value.close.call_count, 2)

    def test_mailpit_rejects_certificate_errors_without_retry(self):
        with patch.object(runtime, 'PortForward', autospec=True) as forward, \
             patch.object(runtime, 'capture_leaf', side_effect=runtime.ssl.SSLCertVerificationError()):
            with self.assertRaises(runtime.ssl.SSLCertVerificationError):
                runtime.capture_pod_leaf(['kubectl'], 'pod/capture-123', 1025, object(), 'mailpit', True)
            self.assertEqual(forward.call_count, 1)

    def test_rotation_requires_original_pod_listener_and_agent_lifetimes(self):
        def pod(uid, listener, agent):
            return {'metadata': {'uid': uid}, 'status': {
                'containerStatuses': [{'name': 'mailpit', 'restartCount': listener}],
                'initContainerStatuses': [{'name': 'renew-leaf', 'restartCount': agent}]}}
        old = pod('original', 0, 0)
        runtime.verify_rotation_pod('mailpit', old, old)
        for new in [pod('replacement', 0, 0), pod('original', 1, 0), pod('original', 0, 1)]:
            with self.subTest(new=new), self.assertRaises(RuntimeError):
                runtime.verify_rotation_pod('mailpit', old, new)

    def test_split_announcement_returns_actual_child_listener(self):
        child = self.child("import socket,sys,time; s=socket.socket(); s.bind(('127.0.0.1',0)); s.listen(); "
                           "print('Forwarding from 127.0.0.1:',end='',flush=True); time.sleep(.05); "
                           "print(str(s.getsockname()[1])+' -> 8080',flush=True); time.sleep(30)")
        forward = runtime.PortForward(child, 'ignored')
        try:
            with runtime.socket.create_connection(('127.0.0.1', forward.port), timeout=1):
                pass
            forward.check()
        finally:
            forward.close()
        self.assertIsNotNone(forward.process.returncode)

    def test_unrelated_listener_cannot_satisfy_readiness(self):
        with runtime.socket.socket() as old:
            old.bind(('127.0.0.1', 0))
            old.listen()
            with self.assertRaisesRegex(RuntimeError, 'announced its own'):
                runtime.PortForward(self.child('import time; time.sleep(30)'), 'ignored', timeout=.1)
            self.assertEqual(old.getsockopt(runtime.socket.SOL_SOCKET, runtime.socket.SO_ACCEPTCONN), 1)

    def test_timeout_reaps_child_and_rejects_nonloopback_announcement(self):
        with tempfile.TemporaryDirectory() as tmp:
            pid = Path(tmp) / 'pid'
            source = (f'import os,time; open({str(pid)!r},"w").write(str(os.getpid())); '
                      'print("Forwarding from 0.0.0.0:12345 -> 8080",flush=True); time.sleep(30)')
            with self.assertRaisesRegex(RuntimeError, 'announced its own'):
                runtime.PortForward(self.child(source), 'ignored', timeout=.5)
            with self.assertRaises(ProcessLookupError):
                os.kill(int(pid.read_text()), 0)

    def test_public_browser_port_requires_its_own_listener_at_the_expected_port(self):
        wrong = self.child('import time; print("Forwarding from 127.0.0.1:12121 -> 7443", flush=True); time.sleep(2)')
        with self.assertRaisesRegex(RuntimeError, 'announced its own'):
            runtime.PortForward(wrong, 'ignored', remote_port=7443, local_port=7443, timeout=.1)
        correct = self.child('import sys,time; assert sys.argv[-1]=="7443:7443"; print("Forwarding from 127.0.0.1:7443 -> 7443", flush=True); time.sleep(2)')
        forward = runtime.PortForward(correct, 'ignored', remote_port=7443, local_port=7443)
        try:
            self.assertEqual(forward.port, 7443)
        finally:
            forward.close()

    def test_exit_after_readiness_is_detected(self):
        forward = runtime.PortForward(self.child('import time; print("Forwarding from 127.0.0.1:12345 -> 8080",flush=True); time.sleep(.1)'), 'ignored')
        try:
            forward.process.wait(timeout=2)
            with self.assertRaisesRegex(RuntimeError, 'owned port-forward exited'):
                forward.check()
        finally:
            forward.close()


if __name__ == '__main__':
    unittest.main()
