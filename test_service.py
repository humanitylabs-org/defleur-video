"""Bounded real-FFmpeg and authenticated HTTP regression suite."""
from contextlib import closing
import hashlib
import http.client
import io
import json
import os
from pathlib import Path
import secrets
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
import unittest
import copy
import re
import sys
import wave
from unittest.mock import patch
from typing import Any

import service


class MediaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory(prefix="defleur-test-", dir=os.environ.get("TMPDIR"))
        cls.root = Path(cls.temp.name)
        cls.source = cls.root / "source.mp4"
        subprocess.run(["/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=24",
                        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-t", "2",
                        "-c:v", "libx264", "-threads", "1", "-c:a", "aac", "-movflags", "+faststart", str(cls.source)],
                       check=True, timeout=30)
        cls.token = secrets.token_hex(24)
        cls.server = service.make_server(cls.root / "data", cls.token, port=0)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.store.close()
        cls.thread.join(timeout=5)
        cls.server.server_close()
        cls.temp.cleanup()

    def request(self, method, path, body=None, kind="application/json", auth=True) -> tuple[int, Any]:
        c = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=45)
        headers = {"Content-Type": kind}
        if auth:
            headers["Authorization"] = "Bearer " + self.token
        c.request(method, path, body, headers)
        response = c.getresponse()
        status, mime = response.status, response.getheader("Content-Type")
        data = response.read()
        c.close()
        return status, json.loads(data) if mime == "application/json" else data

    def test_connections_commit_rollback_and_close_without_gc(self):
        # Hold strong references so garbage collection cannot hide a leak.
        store = service.Store(self.root / "connection-regression")
        store.stop.set(); store.worker.join(timeout=2)
        connections = []
        real_connect = sqlite3.connect
        def tracked(*args, **kwargs):
            c = real_connect(*args, **kwargs)
            if Path(args[0]) == store.db:
                connections.append(c)
            return c
        try:
            with patch.object(service.sqlite3, "connect", side_effect=tracked):
                with store.connect() as c:
                    c.execute("CREATE TABLE probe(value TEXT)")
                    c.execute("INSERT INTO probe VALUES ('committed')")
                with self.assertRaisesRegex(RuntimeError, "rollback"):
                    with store.connect() as c:
                        c.execute("INSERT INTO probe VALUES ('rolled back')")
                        raise RuntimeError("rollback")
                for _ in range(200):
                    with store.connect() as c:
                        self.assertEqual([r[0] for r in c.execute("SELECT value FROM probe")], ["committed"])
                for c in connections:
                    with self.assertRaisesRegex(sqlite3.ProgrammingError, "closed"):
                        c.execute("SELECT 1")
            self.assertEqual(len(connections), 202)
        finally:
            store.close()

    def test_idle_worker_closes_connections(self):
        connections = []
        real_connect = sqlite3.connect
        def tracked(*args, **kwargs):
            c = real_connect(*args, **{**kwargs, "check_same_thread": False})
            if Path(args[0]) == self.root / "idle-regression" / "state.sqlite3":
                connections.append(c)
            return c
        with patch.object(service.sqlite3, "connect", side_effect=tracked):
            store = service.Store(self.root / "idle-regression")
            time.sleep(.4)
            store.close()
        self.assertGreaterEqual(len(connections), 2)
        for c in connections:
            with self.assertRaisesRegex(sqlite3.ProgrammingError, "closed"):
                c.execute("SELECT 1")

    def test_helper_hash_and_symlink_rejected(self):
        import workflow
        with tempfile.TemporaryDirectory(dir=self.root) as temp:
            root = Path(temp)
            rel, _ = workflow.HELPERS['assemble_pcm']
            file = root / rel
            file.parent.mkdir(parents=True)
            file.write_text('raise RuntimeError("must never execute")')
            with patch.object(workflow, 'UPSTREAM_ROOT', root):
                with self.assertRaisesRegex(service.Rejected, 'hash mismatch'):
                    workflow.helper('assemble_pcm')
                self.assertFalse(workflow.capabilities(False)['helpers']['assemble_pcm']['available'])
                file.unlink()
                file.symlink_to(self.source)
                with self.assertRaisesRegex(service.Rejected, 'missing'):
                    workflow.helper('assemble_pcm')

    def test_bundled_helpers_match_upstream_hashes(self):
        import workflow
        for name in workflow.HELPERS:
            workflow.helper(name)
        self.assertEqual(workflow.sha(workflow.UPSTREAM_ROOT / workflow.DEFAULTS[0]), workflow.DEFAULTS[1])
        caps = workflow.capabilities(False)
        self.assertTrue(all(h['available'] for h in caps['helpers'].values()))
        self.assertFalse(caps['acoustic_ctc']['available'])

    def test_capture_lock_matches_pin_and_notice_and_patched_zod(self):
        import workflow
        lock = json.loads((workflow.CAPTURE_DIR / "package-lock.json").read_text())["packages"]
        pin = json.loads((workflow.CAPTURE_DIR / "package.json").read_text())["dependencies"]["puppeteer-core"]
        self.assertEqual(lock["node_modules/puppeteer-core"]["version"], pin)
        self.assertIn(f"puppeteer-core {pin} ", workflow.doc("notice").read_text())
        zod = tuple(int(n) for n in lock["node_modules/zod"]["version"].split("."))
        self.assertGreaterEqual(zod, (4, 6, 6))  # every zod below 4.6.6 is affected by the Dependabot advisory

    def test_actual_vfr_requires_picture_ledger(self):
        import workflow
        with tempfile.TemporaryDirectory(dir=self.root) as temp:
            root = Path(temp)
            source = root / 'vfr.mp4'
            subprocess.run(['/usr/bin/ffmpeg', '-v', 'error', '-i', str(self.source),
                '-vf', 'select=not(eq(n\\,5))', '-fps_mode', 'vfr', '-c:v', 'libx264',
                '-threads', '1', '-c:a', 'copy', str(source)], check=True, timeout=30)
            metadata = service.probe(source)
            result = workflow.run('source-audio', {}, source, root / 'probe', metadata,
                service.native, None, time.monotonic() + 60, service.input_args)
            receipt = json.loads((root / 'probe/source-probe.json').read_text())
            self.assertFalse(receipt['fps']['constant_frame_rate'])
            self.assertEqual(receipt['mapping_support'], 'requires-pts-picture-ledger')
            self.assertFalse(result['summary']['constant_frame_rate'])
            fake = {'result': result}
            with self.assertRaisesRegex(service.Rejected, 'CFR'):
                workflow.validate('pcm-assemble', {'audio_job': 'a' * 32, 'segments': [{'start_s': 0, 'end_s': 1, 'reason': 'VFR rejection'}]},
                                  metadata, lambda jid, stages: (fake, root / 'probe'))

    def fake_transcriber(self, words, models=("Systran/faster-whisper-small",)):
        from http.server import BaseHTTPRequestHandler, HTTPServer
        seen = []
        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass
            def reply(self, value):
                data = json.dumps(value).encode()
                self.send_response(200); self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)
            def do_GET(self):
                self.reply({"data": [{"id": m} for m in models]})
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                seen.append(body)
                self.reply({"language": "en", "duration": 2.0, "text": " ".join(w["word"] for w in words),
                            "segments": [{"id": 0, "start": 0.0, "end": 2.0, "text": "x"}], "words": words})
        server = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_port}", seen

    def stage(self, pid, name, value, ok=True):
        from client import Client
        client = Client(f"http://127.0.0.1:{self.server.server_port}", self.token)
        status, job = self.request("POST", f"/v1/projects/{pid}/stages/{name}", json.dumps(value))
        self.assertEqual(status, 202, job)
        job = client.wait(job["id"], True)
        if ok:
            self.assertEqual(job["state"], "needs_review", job.get("error"))
            self.assertFalse(job["delivery_approved"])
        return job

    def artifact(self, jid, name):
        status, data = self.request("GET", f"/v1/jobs/{jid}/stage-artifacts/{name}")
        self.assertEqual(status, 200, (jid, name))
        return data if isinstance(data, (dict, list)) else json.loads(data)

    def remote(self, method, path, body=None, kind="application/json", runner="mac"):
        c = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=60)
        headers = {"Content-Type": kind, "Authorization": "Bearer " + self.token, "X-DeFleur-Runner": runner}
        c.request(method, path, body, headers)
        r = c.getresponse()
        status, mime, data = r.status, r.getheader("Content-Type"), r.read()
        c.close()
        return status, json.loads(data) if mime == "application/json" else data

    def claim(self, free=1, version=None, runner="mac"):
        return self.remote("POST", "/v1/remote/claim", json.dumps({"runner": runner, "label": "the Mac", "arch": "arm64",
                           "version": version or service.VERSION, "slots": 3, "free_slots": free}))

    def run_remote(self, job, tamper=None):
        """Do what the Mac render worker does: fetch the bundle, run stage_runner.py on it, hand back a tar."""
        import tarfile
        import stage_runner
        status, data = self.remote("GET", job["bundle"])
        self.assertEqual(status, 200, data)
        work = Path(tempfile.mkdtemp(prefix="remote-997-", dir=self.root))
        with tarfile.open(fileobj=io.BytesIO(data)) as tar:
            names = tar.getnames()
            tar.extractall(work, filter="data")
        result = stage_runner.run(work)
        if tamper:
            tamper(work / "out")
        body = io.BytesIO()
        with tarfile.open(fileobj=body, mode="w") as tar:
            tar.add(work / "out" / "result.json", "result.json")
            tar.add(work / "out" / "stage", "stage")
        shutil.rmtree(work)
        return names, result, self.remote("POST", f"/v1/remote/jobs/{job['id']}/result", body.getvalue(), "application/x-tar")

    def test_remote_stage_round_trip_matches_a_local_render(self):
        """A runner takes a waiting render stage, runs the same code on a bundle and hands back the same bytes."""
        import remote_stages
        self.addCleanup(self.server.store.remote.gone, "mac")   # the class shares one server
        from client import Client
        client = Client(f"http://127.0.0.1:{self.server.server_port}", self.token)
        pid = client.upload(self.source)["id"]
        src = self.stage(pid, "source-audio", {})
        value = {"audio_job": src["id"], "segments": [{"start_s": 0, "end_s": .5, "reason": "a"}, {"start_s": 1.1, "end_s": 2, "reason": "b"}]}
        local = self.stage(pid, "pcm-assemble", value)          # no runner: this box renders it, as before
        self.assertNotIn("remote", local)
        self.assertNotIn("render_host", local["result"])
        with patch.object(remote_stages, "REMOTE_STAGES", frozenset({"pcm-assemble"})):
            status, idle = self.claim()                          # runner checks in with room, nothing to take yet
            self.assertEqual((status, idle), (200, {"job": None}))
            status, job = self.request("POST", f"/v1/projects/{pid}/stages/pcm-assemble", json.dumps(value))
            self.assertEqual(status, 202, job)
            time.sleep(1.0)
            self.assertEqual(client.wait(job["id"], False)["state"], "queued")   # waits for the runner, not this box
            where = self.remote("GET", "/v1/remote/status")[1]
            self.assertEqual([(j["id"], j["where"]) for j in where["jobs"]], [(job["id"], "waiting_for_runner")])
            self.assertEqual(self.claim(version="0.0.1", runner="old")[0], 422)   # another app version never gets work
            status, taken = self.claim()
            self.assertEqual(taken["job"]["id"], job["id"])
            self.assertEqual(self.remote("GET", "/v1/remote/status")[1]["jobs"][0]["where"], "runner")
            self.assertEqual(self.remote("GET", taken["job"]["bundle"], runner="other")[0], 422)
            self.assertEqual(self.remote("POST", f"/v1/remote/jobs/{job['id']}/heartbeat",
                                         json.dumps({"progress": {"phase": "assemble", "started": time.time()}}))[0], 200)
            self.assertEqual(client.wait(job["id"], False)["progress"]["phase"], "assemble")
            names, _, (status, done) = self.run_remote(taken["job"])
        self.assertEqual(status, 200, done)
        self.assertIn("project/source.mp4", names)
        self.assertIn(f"project/{src['id']}.stage/source.wav", names)
        self.assertEqual(done["state"], "needs_review")
        self.assertEqual(done["result"]["render_host"], "the Mac")
        self.assertEqual(done["remote"], {"host": "the Mac", "state": "done", "note": None})
        self.assertEqual([(a["name"], a["sha256"]) for a in done["result"]["artifacts"]],
                         [(a["name"], a["sha256"]) for a in local["result"]["artifacts"]])
        bundle = self.root / "remote-pcm-bundle"
        client.stage_bundle(job["id"], bundle)                   # served exactly like a local stage
        self.assertTrue((bundle / "edited.wav").is_file())

    def test_remote_stage_given_back_tampered_or_silent_renders_here(self):
        import remote_stages
        self.addCleanup(self.server.store.remote.gone, "mac")   # the class shares one server
        from client import Client
        client = Client(f"http://127.0.0.1:{self.server.server_port}", self.token)
        pid = client.upload(self.source)["id"]
        with patch.object(remote_stages, "REMOTE_STAGES", frozenset({"resolve-preset"})):
            self.claim()
            first = self.request("POST", f"/v1/projects/{pid}/stages/resolve-preset", "{}")[1]
            taken = self.claim()[1]["job"]
            self.assertEqual(taken["id"], first["id"])
            def tamper(out):
                f = next((out / "stage").iterdir())
                f.write_bytes(f.read_bytes() + b" ")
            _, _, (status, error) = self.run_remote(taken, tamper)
            self.assertEqual(status, 422)
            self.assertIn("differs from result.json", error["error"])
            self.assertEqual(client.wait(first["id"], False)["state"], "running")   # still the runner's
            # The runner gives it back (here: after the bad upload): this box renders it.
            self.assertEqual(self.remote("POST", f"/v1/remote/jobs/{first['id']}/give-back",
                                         json.dumps({"error": "Mac unreachable"}))[0], 200)
            back = client.wait(first["id"], True)
            self.assertEqual(back["state"], "needs_review", back.get("error"))
            self.assertEqual(back["remote"], {"host": "the Mac", "state": "returned", "note": "Mac unreachable"})
            self.assertNotIn("render_host", back["result"])
            # A runner that stops reporting: its stage goes back to this box.
            self.claim()
            second = self.request("POST", f"/v1/projects/{pid}/stages/resolve-preset", "{}")[1]
            self.assertEqual(self.claim()[1]["job"]["id"], second["id"])
            with patch.object(remote_stages, "SILENT_S", 0), patch.object(remote_stages, "LIVE_S", 0):
                self.server.store.next_reap = 0
                back = client.wait(second["id"], True)
            self.assertEqual(back["state"], "needs_review", back.get("error"))
            self.assertEqual(back["remote"]["state"], "returned")
            self.assertEqual(self.remote("POST", f"/v1/remote/jobs/{second['id']}/heartbeat", "{}")[0], 422)

    def test_remote_queue_room_only_while_a_runner_is_live(self):
        import remote_stages
        store = service.Store(self.root / "remote-queue")
        store.stop.set()
        store.worker.join(timeout=2)
        project = store.create(io.BytesIO(self.source.read_bytes()), self.source.stat().st_size)
        with patch.object(remote_stages, "REMOTE_STAGES", frozenset({"resolve-preset"})):
            for _ in range(2):
                store.submit_stage(project["id"], "resolve-preset", {})
            with self.assertRaisesRegex(service.Rejected, "queue full"):   # no runner: the old two-job rule
                store.submit_stage(project["id"], "resolve-preset", {})
            store.remote_claim({"runner": "mac", "label": "the Mac", "arch": "arm64", "version": service.VERSION, "slots": 3, "free_slots": 0})
            with self.assertRaisesRegex(service.Rejected, "queue full"):   # up but no room: still the old rule
                store.submit_stage(project["id"], "resolve-preset", {})
            store.remote_claim({"runner": "mac", "label": "the Mac", "arch": "arm64", "version": service.VERSION, "slots": 3, "free_slots": 3})
            for _ in range(3):                                            # runner with room: room for its 3 slots
                store.submit_stage(project["id"], "resolve-preset", {})
            with self.assertRaisesRegex(service.Rejected, "queue full"):
                store.submit_stage(project["id"], "resolve-preset", {})
        store.close()

    def test_runner_with_zero_free_slots_never_blocks_this_box(self):
        """wizard-os#1025: a runner that is up but has no room (low disk) keeps asking for work with free_slots 0.
        A waiting render stage still renders on this box; only a runner with a free slot holds it, for HOLD_S."""
        import remote_stages
        self.addCleanup(self.server.store.remote.gone, "mac")   # the class shares one server
        from client import Client
        client = Client(f"http://127.0.0.1:{self.server.server_port}", self.token)
        pid = client.upload(self.source)["id"]
        stop = threading.Event()

        def heartbeat(free):                                     # what the Mac's runner does every 3 s
            while not stop.wait(0.2):
                self.claim(free=free)
        with patch.object(remote_stages, "REMOTE_STAGES", frozenset({"resolve-preset"})):
            self.claim(free=0)
            beat = threading.Thread(target=heartbeat, args=(0,), daemon=True)
            beat.start()
            try:
                job = self.request("POST", f"/v1/projects/{pid}/stages/resolve-preset", "{}")[1]
                done = client.wait(job["id"], True)
                status = self.remote("GET", "/v1/remote/status")[1]
            finally:
                stop.set()
                beat.join()
            self.assertEqual(done["state"], "needs_review", done.get("error"))   # rendered here, not stalled
            self.assertNotIn("remote", done)
            self.assertNotIn("render_host", done["result"])
            self.assertEqual([(r["runner"], r["free"]) for r in status["runners"]], [("mac", 0)])
            # A runner that said it has a free slot but does not take the stage (it went quiet, still within
            # LIVE_S) holds it at most HOLD_S, then this box renders it.
            self.claim(free=1)
            with patch.object(remote_stages, "HOLD_S", 1.5):
                started = time.monotonic()
                job = self.request("POST", f"/v1/projects/{pid}/stages/resolve-preset", "{}")[1]
                time.sleep(0.5)
                self.assertEqual(client.wait(job["id"], False)["state"], "queued")
                self.assertEqual(self.remote("GET", "/v1/remote/status")[1]["jobs"][0]["where"], "waiting_for_runner")
                done = client.wait(job["id"], True)
            self.assertEqual(done["state"], "needs_review", done.get("error"))
            self.assertNotIn("remote", done)
            self.assertLess(time.monotonic() - started, 10)

    def test_a_stage_that_falls_back_says_why(self):
        """wizard-os#1025: while a runner is up, a stage on this box says why in one plain line (job, status, MCP)."""
        import remote_stages
        store = service.Store(self.root / "remote-why")
        store.stop.set()
        store.worker.join(timeout=2)
        project = store.create(io.BytesIO(self.source.read_bytes()), self.source.stat().st_size)
        claim = {"runner": "mac", "label": "the Mac", "arch": "arm64", "version": service.VERSION, "slots": 3}
        with patch.object(remote_stages, "REMOTE_STAGES", frozenset({"resolve-preset"})):
            job = store.submit_stage(project["id"], "resolve-preset", {})
            self.assertNotIn("render_place", store.job(job["id"]))              # no runner: nothing changes
            with self.assertRaisesRegex(service.Rejected, "note"):
                store.remote_claim({**claim, "free_slots": 0, "note": "line\nbreak"})
            store.remote_claim({**claim, "free_slots": 0, "note": "The Mac is low on disk"})
            self.assertEqual(store.job(job["id"])["render_place"],
                             {"where": "waiting_here", "host": None, "why": "The Mac is low on disk",
                              "status": "The Mac is low on disk: waiting for this box's render slot (one at a time)"})
            row = store.remote_status()["jobs"][0]
            self.assertEqual((row["where"], row["why"]), ("waiting_here", "The Mac is low on disk"))
            self.assertEqual(store.remote_status()["runners"][0]["note"], "The Mac is low on disk")
            with store.connect() as c:
                c.execute("UPDATE jobs SET state='running' WHERE id=?", (job["id"],))
            self.assertEqual(store.job(job["id"])["render_place"]["status"], "The Mac is low on disk: rendering on this box, one at a time")
            with store.connect() as c:
                c.execute("UPDATE jobs SET state='queued' WHERE id=?", (job["id"],))
            store.remote_claim({**claim, "free_slots": 0})                       # no note: still says why
            self.assertEqual(store.job(job["id"])["render_place"]["why"], "The Mac has no free render slot")
            with patch.object(remote_stages, "HOLD_S", 0):                     # room, but it did not take it in time
                with patch.object(store.remote, "ready", return_value=[{**store.remote.live()[0], "free": 1}]):
                    self.assertEqual(store.job(job["id"])["render_place"]["why"], "The Mac did not take it within 0 s")
            taken = store.remote_claim({**claim, "free_slots": 1})["job"]       # room: the Mac takes it
            other = store.submit_stage(project["id"], "resolve-preset", {})
            store.remote_claim({**claim, "free_slots": 0})                       # full with our stage: holds the next one
            self.assertEqual(store.job(other["id"])["render_place"]["where"], "waiting_for_runner")
            with patch.object(remote_stages, "HOLD_S", 0):
                self.assertEqual(store.job(other["id"])["render_place"]["why"], "The Mac's render slots are all busy")
            self.assertEqual(store.job(taken["id"])["render_place"], {"where": "runner", "host": "the Mac", "status": "Rendering on the Mac"})
            store.remote_give_back(taken["id"], "mac", {"error": "colima did not start"})
            self.assertEqual(store.job(taken["id"])["render_place"]["status"],
                             "The Mac gave this render back (colima did not start): waiting for this box's render slot (one at a time)")
        store.close()
        running, done = self._mcp_py("""
run = {"id": "r", "kind": "render_final", "project": "p", "state": "running", "step": "final-render", "created": 1000.0,
       "render_status": "The Mac is low on disk: rendering on this box, one at a time"}
print(json.dumps([mcp_server.public_run(run, now=1100.0), mcp_server.public_run({**run, "state": "done", "result": {}}, now=1100.0)]))
""")
        self.assertEqual(running["render_status"], "The Mac is low on disk: rendering on this box, one at a time")
        self.assertNotIn("render_status", done)

    def test_piece1_stages_over_http(self):
        import workflow
        from client import Client
        client = Client(f"http://127.0.0.1:{self.server.server_port}", self.token)
        pid = client.upload(self.source)["id"]
        other = client.upload(self.source)["id"]
        src = self.stage(pid, "source-audio", {})
        self.assertEqual(src["result"]["summary"]["frames"], 48)
        self.assertTrue(src["result"]["summary"]["constant_frame_rate"])
        self.assertEqual(src["result"]["helpers"]["probe_source"], workflow.HELPERS["probe_source"][1])
        bundle = self.root / "source-stage-bundle"
        client.stage_bundle(src["id"], bundle)
        self.assertEqual(json.loads((bundle / "source-probe.json").read_text())["fps"]["r_frame_rate"], "24")
        self.assertEqual(self.request("GET", f"/v1/jobs/{src['id']}/stage-artifacts/source.wav", auth=False)[0], 401)
        self.assertEqual(self.request("GET", f"/v1/jobs/{src['id']}/stage-artifacts/secrets.json")[0], 404)
        self.assertEqual(self.request("GET", f"/v1/jobs/{src['id']}/preview")[0], 409)
        # Never paths, shell, unknown stages or cross-project references.
        for stage, value in [("shell", {}), ("source-audio", {"command": "id"}),
                             ("pcm-assemble", {"audio_job": src["id"], "segments": [{"start_s": 0, "end_s": 1, "reason": "x"}], "path": "/etc"}),
                             ("asr", {"audio_job": "../../etc/passwd", "language": "en"}),
                             ("resolve-preset", {"owner": {"caption": {"font_path": "/etc/passwd"}}}),
                             ("pcm-assemble", {"audio_job": src["id"], "segments": [{"start_s": 0, "end_s": 9, "reason": "beyond source"}]})]:
            self.assertEqual(self.request("POST", f"/v1/projects/{pid}/stages/{stage}", json.dumps(value))[0], 422, (stage, value))
        self.assertEqual(self.request("POST", f"/v1/projects/{other}/stages/pcm-assemble",
            json.dumps({"audio_job": src["id"], "segments": [{"start_s": 0, "end_s": 1, "reason": "x"}]}))[0], 422)

        preset = self.stage(pid, "resolve-preset", {"owner": {"caption": {"max_words": 4}}, "project": {"caption": {"max_words": 3}}})
        bundle = self.root / "preset-stage-bundle"
        client.stage_bundle(preset["id"], bundle)
        resolved = json.loads((bundle / "preset-resolution.json").read_text())
        self.assertEqual(resolved["preset"]["caption"]["max_words"], 3)
        self.assertEqual(len(resolved["sources"]), 3)
        self.assertTrue(resolved["preset"]["caption"]["font_path"].startswith("/usr/share/fonts/"))

        pre = self.stage(pid, "preflight", {"language": "en"})
        self.assertEqual(pre["result"]["summary"]["piece_1_blockers"], [], pre["result"]["summary"])

        words = [{"word": " Hello", "start": 0.1, "end": 0.4, "probability": 0.9}, {"word": " um", "start": 0.6, "end": 0.9, "probability": 0.5},
                 {"word": " world.", "start": 1.2, "end": 1.6, "probability": 0.9}]
        url, seen = self.fake_transcriber(words)
        with patch.dict(os.environ, {"TRANSCRIBER_URL": url}):
            asr = self.stage(pid, "asr", {"audio_job": src["id"], "language": "en"})
        bundle = self.root / "asr-stage-bundle"
        client.stage_bundle(asr["id"], bundle)
        receipt = json.loads((bundle / "asr.json").read_text())
        for key in ("model_requested", "model_resolved", "device", "compute_type", "language_requested", "language_detected",
                    "language_probability", "duration", "words", "segments", "seconds", "limitation"):
            self.assertIn(key, receipt)
        self.assertEqual([w["word"] for w in receipt["words"]], ["Hello", "um", "world."])
        self.assertEqual([w["id"] for w in receipt["words"]], [0, 1, 2])
        self.assertEqual(receipt["segments"][0]["words"][1]["word"], "um")
        self.assertEqual(receipt["provenance"]["audio_sha256"], hashlib.sha256((bundle / "asr-input.wav").read_bytes()).hexdigest())
        self.assertIn(b'name="timestamp_granularities[]"\r\n\r\nword', seen[0])
        with wave.open(str(bundle / "asr-input.wav")) as w:
            self.assertEqual((w.getframerate(), w.getnchannels()), (16000, 1))
        # Transcriber absent or model missing: clear failure, no fake transcript.
        with patch.dict(os.environ, {"TRANSCRIBER_URL": "http://127.0.0.1:9"}):
            failed = self.stage(pid, "asr", {"audio_job": src["id"], "language": "en"}, ok=False)
        self.assertEqual(failed["state"], "failed")
        self.assertIn("Install the Transcriber app", failed["error"])
        url2, _ = self.fake_transcriber(words, models=("other/model",))
        with patch.dict(os.environ, {"TRANSCRIBER_URL": url2}):
            failed = self.stage(pid, "asr", {"audio_job": src["id"], "language": "en"}, ok=False)
        self.assertIn("not installed", failed["error"])
        self.assertEqual(self.request("POST", f"/v1/projects/{pid}/stages/align", json.dumps({"asr_job": asr["id"], "language": "de"}))[0], 422)
        self.assertEqual(self.request("POST", f"/v1/projects/{pid}/stages/align", json.dumps({"asr_job": asr["id"], "language": "en", "model": "../x"}))[0], 422)
        self.assertEqual(self.request("POST", f"/v1/projects/{pid}/stages/acoustic-ctc",
            json.dumps({"asr_job": asr["id"], "language": "en", "start_s": 0, "end_s": 1}))[0], 422)

        # Cut the filler "um" (0.5-1.1 s).
        segments = [{"start_s": 0, "end_s": .5, "reason": "Hello"}, {"start_s": 1.1, "end_s": 2, "reason": "world, filler removed"}]
        asm = self.stage(pid, "pcm-assemble", {"audio_job": src["id"], "segments": segments})
        self.assertAlmostEqual(asm["result"]["summary"]["duration_s"], 1.4, places=6)
        bundle = self.root / "pcm-stage-bundle"
        client.stage_bundle(asm["id"], bundle)
        ledger = json.loads((bundle / "edit-map.json").read_text())
        self.assertEqual(ledger["samples"], int(1.4 * 48000))
        with wave.open(str(bundle / "source.wav")) as s, wave.open(str(bundle / "edited.wav")) as e:
            # Sample-exact apart from the 5 ms de-click ramp (240 samples) after the splice (wizard-os#1078).
            s.setpos(int(1.1 * 48000) + 240); tail = s.readframes(int(.9 * 48000) - 240)
            e.setpos(int(.5 * 48000) + 240); self.assertEqual(e.readframes(int(.9 * 48000) - 240), tail)
        self.assertEqual(json.loads((bundle / "declick.json").read_text())["splices"][0]["ramp_samples"], 240)
        regions = [{"mode": "keep", "start_s": .1, "end_s": .4, "word": "Hello"}, {"mode": "drop", "start_s": .6, "end_s": .9, "word": "um"},
                   {"mode": "keep", "start_s": 1.2, "end_s": 1.6, "word": "world"}]
        audit = self.stage(pid, "speech-cut-audit", {"assemble_job": asm["id"], "regions": regions})
        self.assertTrue(audit["result"]["summary"]["pass"])
        self.assertEqual(audit["result"]["summary"]["edges"], 4)
        names = {a["name"] for a in audit["result"]["artifacts"]}
        self.assertTrue({"0-start-waveform.png", "1-end-spectrogram.png", "cut-regression.json"} <= names)
        bad = self.stage(pid, "speech-cut-audit", {"assemble_job": asm["id"], "regions": [{"mode": "keep", "start_s": .6, "end_s": .9}]})
        self.assertFalse(bad["result"]["summary"]["pass"])
        scan = self.stage(pid, "acoustic-scan", {"assemble_job": asm["id"], "window_s": 1.0})
        windows = scan["result"]["summary"]["windows"]
        self.assertEqual(windows, 2)
        gate = {"assemble_job": asm["id"], "audit_job": audit["id"], "scan_job": scan["id"],
                "filler_review": {"full_pass_reviewed": True, "candidates": [{"word": "um", "source_start_s": .6, "source_end_s": .9, "action": "removed", "reason": "hesitation filler"}]},
                "acoustic_review": [{"window": i, "findings": "synthetic tone; no clicks visible"} for i in range(windows)],
                "reviewed_edges": [{"segment": s, "edge": e, "decision": "keep", "findings": "synthetic tone edge"} for s in (0, 1) for e in ("start", "end")]}
        self.assertEqual(self.request("POST", f"/v1/projects/{pid}/stages/dialogue-gate", json.dumps({**gate, "acoustic_review": gate["acoustic_review"][:1]}))[0], 422)
        result = self.stage(pid, "dialogue-gate", gate)
        self.assertTrue(result["result"]["summary"]["dialogue_gate_pass"], result["result"]["summary"])
        self.assertEqual(result["result"]["helpers"]["audio_gate"], workflow.HELPERS["audio_gate"][1])
        missing = self.stage(pid, "dialogue-gate", {**gate, "reviewed_edges": gate["reviewed_edges"][:3]})
        self.assertFalse(missing["result"]["summary"]["dialogue_gate_pass"])
        self.assertIn("every segment edge", missing["result"]["summary"]["error"])
        failing = self.stage(pid, "dialogue-gate", {**gate, "audit_job": bad["id"]})
        self.assertIn("phonetic checks did not pass", failing["result"]["summary"]["error"])

        # Piece 2: face audit / fixed crop, James' caption_layer + encode.py, delivery gate (no face in testsrc2 -> flagged).
        with patch.dict(os.environ, {"TRANSCRIBER_URL": url}):
            easr = self.stage(pid, "asr", {"audio_job": asm["id"], "language": "en"})
        crop = self.stage(pid, "face-crop", {"assemble_job": asm["id"]})
        cs = crop["result"]["summary"]
        self.assertFalse(cs["pass"])
        self.assertIn("no face found: centered crop", cs["setups"][0]["flags"])
        self.assertEqual(cs["setups"][0]["crop"], [110, 0, 100, 180])
        self.assertEqual(self.request("POST", f"/v1/projects/{pid}/stages/final-render",
                         json.dumps({"assemble_job": asm["id"], "crop_job": crop["id"], "edited_asr_job": asr["id"]}))[0], 422)
        render = self.stage(pid, "final-render", {"assemble_job": asm["id"], "crop_job": crop["id"], "edited_asr_job": easr["id"]})
        rs = render["result"]["summary"]
        self.assertEqual((rs["width"], rs["height"], rs["frames"]), (1080, 1920, 34), rs)
        self.assertTrue(all(v is True for k, v in rs["checks"].items() if k != "min_source_region_correlation"), rs["checks"])
        self.assertGreaterEqual(rs["checks"]["min_source_region_correlation"], 0.99)
        self.assertEqual(rs["captions"]["words"], 3)
        self.assertEqual(render["result"]["helpers"]["encode"], workflow.HELPERS["encode"][1])
        self.assertEqual(render["result"]["helpers"]["caption_layer"], workflow.HELPERS["caption_layer"][1])
        names = {a["name"] for a in render["result"]["artifacts"]}
        self.assertTrue({"final.mp4", "final-integrity.json", "media-verification.json", "live-check.json", "final-audio.wav"} <= names)
        status, mp4 = self.request("GET", f"/v1/jobs/{render['id']}/stage-artifacts/final.mp4")
        self.assertEqual(status, 200)
        self.assertEqual(hashlib.sha256(mp4).hexdigest(), rs["final_sha256"])
        with patch.dict(os.environ, {"TRANSCRIBER_URL": url}):
            fasr = self.stage(pid, "asr", {"audio_job": render["id"], "language": "en"})
        fscan = self.stage(pid, "acoustic-scan", {"assemble_job": render["id"]})
        self.assertEqual(fscan["result"]["summary"]["audio"], "final-audio.wav")
        dg = {"render_job": render["id"], "final_asr_job": fasr["id"], "final_scan_job": fscan["id"], "dialogue_gate_job": result["id"]}
        self.assertEqual(self.request("POST", f"/v1/projects/{pid}/stages/delivery-gate", json.dumps({**dg, "final_asr_job": easr["id"]}))[0], 422)
        delivery = self.stage(pid, "delivery-gate", dg)
        ds = delivery["result"]["summary"]
        self.assertTrue(ds["delivery_gate_pass"], ds)
        self.assertEqual(ds["words_lost_vs_edited"], [])
        self.assertEqual(delivery["result"]["helpers"]["audio_gate"], workflow.HELPERS["audio_gate"][1])

        project = {"locked_timeline": {"fps": "24", "frames": 34, "duration": 1.4},
                   "visual_plan": {"beats": [{"start": 0, "end": 1.4, **{k: "x" for k in ("spoken_anchor", "viewer_inference", "visual_family", "state_before", "state_after", "causal_action", "caption_treatment", "speaker_return")}}]},
                   "crop_ledger": {"source_mode": "cfr", "ranges": [{"start": 0, "end": 1.4}]}}
        self.assertTrue(self.stage(pid, "validate-project", project)["result"]["summary"]["pass"])
        self.assertFalse(self.stage(pid, "validate-project", {**project, "crop_ledger": {"ranges": []}})["result"]["summary"]["pass"])
        status, docs = self.request("GET", "/v1/workflow/docs")
        self.assertIn("defleur-audio", docs["docs"])
        status, text = self.request("GET", "/v1/workflow/docs/defleur-audio")
        self.assertEqual(text, (workflow.UPSTREAM_ROOT / "skills/defleur-audio/SKILL.md").read_bytes())
        self.assertIn(b"30768288eb1308b18216a5df5eb4648fbce3e55b", self.request("GET", "/v1/workflow/docs/notice")[1])
        self.assertEqual(self.request("GET", "/v1/workflow/docs/..%2Fplugin.json")[0], 404)
        # #26: Runtipi's pre-update backup refuses any file with more than one name; a render must leave none.
        self.assertEqual(self.hard_linked(self.server.store.root), {})
        self.assertEqual(self.request("DELETE", f"/v1/projects/{pid}")[0], 200)
        self.assertEqual(self.request("DELETE", f"/v1/projects/{other}")[0], 200)

    @staticmethod
    def hard_linked(root):
        found = {}
        for dirpath, _, files in os.walk(root):
            for name in files:
                st = os.lstat(os.path.join(dirpath, name))
                if st.st_nlink > 1:
                    found[os.path.relpath(os.path.join(dirpath, name), root)] = st.st_nlink
        return found

    def test_start_up_gives_hard_linked_data_files_their_own_copy(self):
        """#26: data from older versions holds hard-linked stage files, which block the app's update; start-up unlinks them."""
        data = self.root / "unlink26-data"
        stage = data / "p1" / "j1.stage"
        later = data / "p1" / "j2.stage"
        stage.mkdir(parents=True)
        later.mkdir()
        (stage / "source.wav").write_bytes(b"RIFF" + bytes(range(256)) * 64)
        os.chmod(stage / "source.wav", 0o640)
        for n in range(3):
            os.link(stage / "source.wav", later / f"copy{n}.wav")
        (stage / "plain.json").write_text("{}")
        os.symlink(stage / "source.wav", later / "pointer.wav")
        (later / ".edit-map.json.unlink-1.tmp").write_text("half")
        self.assertEqual(len(self.hard_linked(data)), 4)
        store = service.Store(data)
        try:
            self.assertEqual(self.hard_linked(data), {})
            for n in range(3):
                self.assertEqual((later / f"copy{n}.wav").read_bytes(), (stage / "source.wav").read_bytes())
            self.assertEqual(os.stat(later / "copy0.wav").st_mode & 0o777, 0o640)
            self.assertTrue((later / "pointer.wav").is_symlink())
            self.assertFalse((later / ".edit-map.json.unlink-1.tmp").exists())
            (later / "copy1.wav").write_bytes(b"changed")  # copies are separate files now
            self.assertNotEqual((stage / "source.wav").read_bytes(), b"changed")
        finally:
            store.close()

    def test_caption_spellings_render_and_the_gate_still_counts_spoken_words(self):
        """wizard-os#1021 (always on): the recogniser gets the names, the burned captions get the right spelling, and the
        delivery gate still compares the spoken words (edited ASR vs final ASR); without them nothing changes."""
        from client import Client
        client = Client(f"http://127.0.0.1:{self.server.server_port}", self.token)
        pid = client.upload(self.source)["id"]
        src = self.stage(pid, "source-audio", {})
        words = [{"word": " the", "start": 0.1, "end": 0.3, "probability": 0.9}, {"word": " PUG", "start": 0.35, "end": 0.6, "probability": 0.9},
                 {"word": " wudgies,", "start": 0.62, "end": 0.95, "probability": 0.9}, {"word": " Mrs.", "start": 1.1, "end": 1.3, "probability": 0.9},
                 {"word": " Nover.", "start": 1.35, "end": 1.8, "probability": 0.9}]
        url, seen = self.fake_transcriber(words)
        sw = Path(tempfile.mkdtemp(dir=self.root))
        spell = {"pug wudgies": "Pukwudgies", "novair|nover": "Novaire"}
        with patch.dict(os.environ, {"TRANSCRIBER_URL": url, "WIZARD_SWITCHES_DIR": str(sw)}):
            self.assertNotIn("caption-spellings", {s["id"] for s in service.switches_doc()["switches"]})
            asr = self.stage(pid, "asr", {"audio_job": src["id"], "language": "en"})
            self.assertNotIn(b'name="prompt"', seen[-1])  # no names given: the request is unchanged
            self.assertNotIn("prompt", self.artifact(asr["id"], "asr.json")["provenance"])
            segments = [{"start_s": 0, "end_s": 2, "reason": "whole take"}]
            asm = self.stage(pid, "pcm-assemble", {"audio_job": src["id"], "segments": segments})
            audit = self.stage(pid, "speech-cut-audit", {"assemble_job": asm["id"], "regions": [{"mode": "keep", "start_s": .1, "end_s": 1.8}]})
            scan = self.stage(pid, "acoustic-scan", {"assemble_job": asm["id"]})
            n = scan["result"]["summary"]["windows"]
            gate = self.stage(pid, "dialogue-gate", {"assemble_job": asm["id"], "audit_job": audit["id"], "scan_job": scan["id"],
                              "filler_review": {"full_pass_reviewed": True, "candidates": [], "none_found": True},
                              "acoustic_review": [{"window": i, "findings": "synthetic tone"} for i in range(n)],
                              "reviewed_edges": [{"segment": 0, "edge": e, "decision": "keep", "findings": "edge"} for e in ("start", "end")]})
            easr = self.stage(pid, "asr", {"audio_job": asm["id"], "language": "en"})
            crop = self.stage(pid, "face-crop", {"assemble_job": asm["id"]})
            body = {"assemble_job": asm["id"], "crop_job": crop["id"], "edited_asr_job": easr["id"]}
            for bad in ({"x": ""}, {}, "pug"):
                self.assertEqual(self.request("POST", f"/v1/projects/{pid}/stages/final-render",
                                              json.dumps({**body, "caption_spellings": bad}))[0], 422, bad)
            self.assertEqual(self.request("POST", f"/v1/projects/{pid}/stages/asr",
                                          json.dumps({"audio_job": src["id"], "language": "en", "vocabulary": "Novaire"}))[0], 422)
            hinted = self.stage(pid, "asr", {"audio_job": src["id"], "language": "en", "vocabulary": ["Novaire", "Pukwudgies"]})
            self.assertIn(b'name="prompt"\r\n\r\nNames and terms: Novaire, Pukwudgies.', seen[-1])
            self.assertEqual(self.artifact(hinted["id"], "asr.json")["provenance"]["prompt"],
                             "Names and terms: Novaire, Pukwudgies.")
            render = self.stage(pid, "final-render", {**body, "caption_spellings": spell})
            rs = render["result"]["summary"]
            self.assertTrue(all(v is True for k, v in rs["checks"].items() if k != "min_source_region_correlation"), rs["checks"])
            timeline = self.artifact(render["id"], "locked-timeline.json")
            self.assertEqual([w["word"] for w in timeline["words"]], ["the", "Pukwudgies,", "Mrs.", "Novaire."])
            self.assertEqual(timeline["transcript"], "the Pukwudgies, Mrs. Novaire.")
            self.assertEqual(rs["captions"]["words"], 4)
            self.assertEqual([(a["heard"], a["caption"]) for a in rs["captions"]["spellings"]["applied"]],
                             [("PUG wudgies,", "Pukwudgies,"), ("Nover.", "Novaire.")])
            report = self.artifact(render["id"], "caption-spellings.json")
            self.assertEqual((report["caption_words_before"], report["caption_words_after"]), (5, 4))
            # The delivery gate reads the spoken words: its edited transcript is the raw ASR, five words, not the captions.
            fasr = self.stage(pid, "asr", {"audio_job": render["id"], "language": "en"})
            fscan = self.stage(pid, "acoustic-scan", {"assemble_job": render["id"]})
            delivery = self.stage(pid, "delivery-gate", {"render_job": render["id"], "final_asr_job": fasr["id"],
                                                         "final_scan_job": fscan["id"], "dialogue_gate_job": gate["id"]})
            self.assertEqual(self.artifact(delivery["id"], "final-asr-compare.json")["edited_words"], 5)
            self.assertEqual(delivery["result"]["summary"]["words_lost_vs_edited"], [])
            # Without spellings the plain render burns the raw words (no spellings file).
            plain = self.stage(pid, "final-render", body)
            self.assertNotIn("spellings", plain["result"]["summary"]["captions"])
            self.assertNotIn("caption-spellings.json", {a["name"] for a in plain["result"]["artifacts"]})
            self.assertEqual([w["word"] for w in self.artifact(plain["id"], "locked-timeline.json")["words"]],
                             ["the", "PUG", "wudgies,", "Mrs.", "Nover."])
        self.assertEqual(self.request("DELETE", f"/v1/projects/{pid}")[0], 200)

    def test_removed_caption_spellings_switch_is_forgotten(self):
        """wizard-os#1021: the caption-spellings switch is gone; a box's saved value for it is cleared at start."""
        sw = Path(tempfile.mkdtemp(dir=self.root))
        with patch.dict(os.environ, {"WIZARD_SWITCHES_DIR": str(sw)}):
            service.forget_removed_switches()  # no file: nothing to do
            self.assertFalse((sw / "switches.json").exists())
            (sw / "switches.json").write_text(json.dumps({"caption-spellings": False, "other": True}))
            self.assertEqual(service.switches_doc()["switches"], [])
            service.forget_removed_switches()
            self.assertEqual(json.loads((sw / "switches.json").read_text()), {"other": True})

    def test_mcp_caption_spellings_and_vocabulary_are_always_on(self):
        code = """
out = {}
out["on"] = mcp_server.check_spellings({"pug wudgies": "Pukwudgies"})
out["vocab_on"] = mcp_server.vocab({"vocabulary": ["Novaire"]})
out["none"] = mcp_server.vocab({})
out["nothing"] = mcp_server.check_spellings(None)
try:
    mcp_server.check_spellings({"x": ""})
except mcp_server.ToolError as e:
    out["bad"] = str(e)
print(json.dumps(out))
"""
        r = self._mcp_py(code)
        self.assertEqual(r["on"], {"pug wudgies": "Pukwudgies"})
        self.assertEqual(r["vocab_on"], {"vocabulary": ["Novaire"]})
        self.assertEqual(r["none"], {})
        self.assertIsNone(r["nothing"])
        self.assertIn("right spelling", r["bad"])

    def test_open_mode_without_token(self):
        from client import Client
        server = service.make_server(self.root / "open-data", "", port=0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            c = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)
            c.request("GET", "/v1/capabilities")
            self.assertEqual(c.getresponse().status, 200)
            c.close()
            self.assertIn("operations", Client(f"http://127.0.0.1:{server.server_port}", "").request("GET", "/v1/capabilities"))
        finally:
            server.shutdown(); server.store.close(); thread.join(timeout=5); server.server_close()
        with self.assertRaises(ValueError):
            service.make_server(self.root / "short", "too-short", port=0)

    def test_auth_and_capabilities(self):
        self.assertEqual(self.request("GET", "/healthz", auth=False)[0], 200)
        self.assertEqual(self.request("GET", "/v1/capabilities", auth=False)[0], 401)
        self.assertEqual(self.request("POST", "/v1/projects", b"bad", auth=False)[0], 401)
        status, data = self.request("GET", "/v1/capabilities")
        self.assertEqual(status, 200)
        self.assertFalse(data["delivery_approval"])
        self.assertFalse(data["ai_calls"])
        self.assertEqual(data["upstream_commit"], service.UPSTREAM)

    def test_real_api_preview_and_persistence(self):
        original = self.source.read_bytes()
        status, project = self.request("POST", "/v1/projects", original, "video/mp4")
        self.assertEqual(status, 201, project)
        pid = project["id"]
        self.assertEqual(project["source_sha256"], hashlib.sha256(original).hexdigest())
        plan = {"segments": [{"start_s": 0, "end_s": 0.6, "reason": "synthetic retained start"},
                             {"start_s": 1.1, "end_s": 1.8, "reason": "synthetic retained close"}]}
        status, job = self.request("POST", f"/v1/projects/{pid}/previews", json.dumps(plan))
        self.assertEqual(status, 202, job)
        jid = job["id"]
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            status, job = self.request("GET", f"/v1/jobs/{jid}")
            if job["state"] not in ("queued", "running"):
                break
            time.sleep(.1)
        self.assertEqual(job["state"], "needs_review", job)
        self.assertFalse(job["delivery_approved"])
        self.assertTrue(job["result"]["full_decode_pass"])
        self.assertEqual(job["result"]["ai_calls"], 0)
        self.assertEqual(job["plan"], plan)
        status, movie = self.request("GET", f"/v1/jobs/{jid}/preview")
        self.assertEqual(status, 200)
        self.assertEqual(hashlib.sha256(movie).hexdigest(), job["result"]["sha256"])
        self.assertEqual((self.server.store.path(pid) / "source.mp4").read_bytes(), original)
        with closing(sqlite3.connect(self.server.store.db)) as c:
            self.assertEqual(c.execute("SELECT state FROM jobs WHERE id=?", (jid,)).fetchone()[0], "needs_review")
        artifact_dir = os.environ.get("VIDEO_TEST_ARTIFACTS")
        if artifact_dir:
            out = Path(artifact_dir)
            out.mkdir(parents=True, exist_ok=True)
            (out / "synthetic-source.mp4").write_bytes(original)
            (out / "synthetic-preview.mp4").write_bytes(movie)
            (out / "job-receipt.json").write_text(json.dumps(job, indent=2))
        self.assertEqual(self.request("DELETE", f"/v1/projects/{pid}")[0], 200)
        self.assertEqual(self.request("GET", f"/v1/projects/{pid}")[0], 404)
        self.assertEqual(self.request("GET", f"/v1/jobs/{jid}")[0], 404)

    def test_reject_untrusted_input(self):
        for data in (b"not a movie", self.source.read_bytes()[:80], b"#EXTM3U\nhttp://127.0.0.1"):
            status, _ = self.request("POST", "/v1/projects", data, "video/mp4")
            self.assertEqual(status, 422)
        for kind in ("text/plain", "image/png", ""):  # video/quicktime is accepted now (iPhone .mov)
            self.assertEqual(self.request("POST", "/v1/projects", self.source.read_bytes(), kind)[0], 422)
        self.assertEqual(self.request("GET", "/v1/projects/../secrets")[0], 404)
        self.assertFalse(list(self.server.store.root.glob("*.upload")))

    def test_external_dref_rejected(self):
        content = bytearray(self.source.read_bytes())
        # Match the COMPLETE dref URL entry, not a handler's raw 'url ' token.
        marker = b"\x00\x00\x00\x0curl \x00\x00\x00\x01"
        index = content.index(marker)
        content[index + 11] = 0
        path = self.root / "external.mp4"
        path.write_bytes(content)
        with self.assertRaisesRegex(service.Rejected, "external"):
            service.mp4_structure(path)

    def test_audio_only_and_oversized_dimensions(self):
        audio = self.root / "audio-only.mp4"
        subprocess.run(["/usr/bin/ffmpeg", "-v", "error", "-i", str(self.source),
                        "-vn", "-c:a", "copy", str(audio)], check=True, timeout=10)
        with self.assertRaisesRegex(service.Rejected, "exactly one video"):
            service.probe(audio)
        wide = self.root / "wide.mp4"
        subprocess.run(["/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=s=1922x2:r=24",
                        "-f", "lavfi", "-i", "sine", "-t", "0.1", "-c:v", "libx264", "-threads", "1",
                        "-c:a", "aac", str(wide)], check=True, timeout=10)
        with self.assertRaises(service.Rejected):
            service.probe(wide)

    def test_truncation_brand_and_native_failure(self):
        content = bytearray(self.source.read_bytes())
        self.assertEqual(content[4:8], b"ftyp")
        content[8:12] = b"qt  "
        path = self.root / "quicktime.mp4"
        path.write_bytes(content)
        with self.assertRaisesRegex(service.Rejected, "ISO MP4"):
            service.mp4_structure(path)
        with self.assertRaisesRegex(service.Rejected, "byte budget"):
            service.mp4_structure(self._empty())
        with self.assertRaisesRegex(service.Rejected, "processing failed"):
            service.native(["/usr/bin/false"], timeout=2)

    def _empty(self):
        path = self.root / "empty.mp4"
        path.write_bytes(b"")
        return path

    def test_http_body_bounds(self):
        for headers in ({"Content-Length": str(service.MAX_UPLOAD + 1)}, {"Transfer-Encoding": "chunked"}):
            c = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
            c.putrequest("POST", "/v1/projects")
            c.putheader("Authorization", "Bearer " + self.token)
            c.putheader("Content-Type", "video/mp4")
            for name, value in headers.items():
                c.putheader(name, value)
            c.endheaders()
            response = c.getresponse()
            self.assertEqual(response.status, 422)
            response.read()
            c.close()

    def test_plan_validation(self):
        invalid = [None, {}, {"segments": []}, {"segments": [{"start_s": True, "end_s": 1, "reason": "r"}]},
                   {"segments": [{"start_s": float("nan"), "end_s": 1, "reason": "r"}]},
                   {"segments": [{"start_s": 0, "end_s": 3, "reason": "r"}]},
                   {"segments": [{"start_s": 0, "end_s": 1, "reason": ""}]},
                   {"segments": [{"start_s": 0, "end_s": 1, "reason": "r", "filter": "movie=/etc/passwd"}]}]
        for value in invalid:
            with self.assertRaises(service.Rejected):
                service.edit_plan(value, 2)
        with self.assertRaises(service.Rejected):
            service.parse_json(b'{"segments":NaN}')

    def test_job_recovery_and_queue_bound(self):
        store = service.Store(self.root / "recovery")
        store.stop.set()
        store.worker.join(timeout=2)
        project = store.create(io.BytesIO(self.source.read_bytes()), self.source.stat().st_size)
        plan = {"segments": [{"start_s": 0, "end_s": 1, "reason": "synthetic"}]}
        first = store.submit(project["id"], plan)
        store.submit(project["id"], plan)
        with self.assertRaisesRegex(service.Rejected, "queue full"):
            store.submit(project["id"], plan)
        with self.assertRaisesRegex(service.Rejected, "active jobs"):
            store.delete(project["id"])
        with self.assertRaisesRegex(RuntimeError, "already owned"):
            service.Store(store.root)
        store.close()
        recovered = service.Store(store.root)
        recovered.stop.set()
        recovered.worker.join(timeout=2)
        self.assertEqual(recovered.job(first["id"])["state"], "failed")
        self.assertIn("interrupted", recovered.job(first["id"])["error"])
        recovered.delete(project["id"])
        recovered.close()

    def test_native_timeout_and_output_bound(self):
        with self.assertRaisesRegex(service.Rejected, "wall-time"):
            service.native(["/usr/bin/sleep", "5"], timeout=.1)
        with self.assertRaisesRegex(service.Rejected, "output limit"):
            service.native(["/usr/bin/yes"], timeout=5)

    def decision(self):
        return {"transcript": {"language": "en", "provenance": "Synthetic timing test, not actual speech or ASR",
                               "words": [{"start_s": 0.1, "end_s": 0.7, "word": "Synthetic"}]},
                "plan": {"segments": [{"start_s": 0, "end_s": 1.8, "reason": "synthetic test span"}],
                         "captions": [{"start_s": 0.125, "end_s": 0.75, "text": "SAFE: 100% [caption]\nLiteral %{pts}: ' \\"}],
                         "framing": {"mode": "crop", "crop": {"x": 20, "y": 10, "width": 90, "height": 160},
                                     "protected_region": {"x": 40, "y": 30, "width": 40, "height": 110}}}}

    def poll(self, jid):
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            status, job = self.request("GET", f"/v1/jobs/{jid}")
            self.assertEqual(status, 200)
            if job["state"] not in ("queued", "running"):
                return job
            time.sleep(.05)
        self.fail("render did not finish")

    def cli(self, *args):
        result = subprocess.run([sys.executable, str(Path(__file__).with_name("client.py")),
                                 "--url", f"http://127.0.0.1:{self.server.server_port}", *args],
                                env={**os.environ, "VIDEO_API_TOKEN": self.token}, capture_output=True, timeout=90)
        self.assertEqual(result.returncode, 0, result.stderr.decode())
        return json.loads(result.stdout)

    def test_standalone_client_caption_crop_and_review_bundle(self):
        source = self.root / "caption-source.mp4"
        subprocess.run(["/usr/bin/ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                        "color=c=blue:s=320x180:r=24,drawbox=x=0:y=0:w=160:h=180:color=red:t=fill",
                        "-f", "lavfi", "-i", "sine=frequency=660:sample_rate=48000", "-t", "2",
                        "-c:v", "libx264", "-threads", "1", "-c:a", "aac", str(source)], check=True, timeout=15)
        project = self.cli("upload", str(source))
        pid = project["id"]
        decision_file = self.root / "decision.json"
        decision_file.write_text(json.dumps(self.decision()))
        decision = self.cli("decision", pid, str(decision_file))
        self.assertEqual(self.cli("decisions", pid)["decisions"], [decision])
        job = self.cli("render", pid, "--decision", decision["id"])
        job = self.cli("status", job["id"], "--wait")
        self.assertEqual(job["state"], "needs_review", job)
        self.assertTrue(job["result"]["captions_burned"])
        self.assertEqual(job["decision_id"], decision["id"])
        self.assertEqual(job["plan"], self.decision()["plan"])
        self.assertFalse(job["delivery_approved"])
        self.assertFalse(job["result"]["review"]["audio_lock"])
        bundle = self.root / "review-bundle"
        self.cli("review", job["id"], str(bundle))
        preview = bundle / "preview.mp4"
        self.assertEqual(service.digest(preview), job["result"]["sha256"])
        self.assertTrue((bundle / "index.html").is_file())
        self.assertEqual(len(job["result"]["review"]["edges"]), 2)
        artifacts = job["result"]["review"]["artifacts"]
        self.assertEqual(len(artifacts), 7)
        for name, artifact in artifacts.items():
            self.assertEqual(service.digest(bundle / name), artifact["sha256"])
            data = (bundle / name).read_bytes()
            if name.endswith(".png"):
                self.assertEqual(data[:8], b"\x89PNG\r\n\x1a\n")
                self.assertEqual(__import__("struct").unpack(">II", data[16:24]), (640, 200))
            else:
                with wave.open(str(bundle / name)) as wav:
                    self.assertEqual(wav.getsampwidth(), 2)
                    self.assertGreater(wav.getnframes(), 1000)
                    self.assertTrue(any(wav.readframes(1000)))
        # Inspect real decoded pixels: caption present only in its interval;
        # crop selects the red source region, not blue right half or letterbox.
        for seconds, captioned in ((.25, True), (1.25, False)):
            pixels = service.native(["/usr/bin/ffmpeg", "-v", "error", *service.input_args(),
                                     "-ss", str(seconds), "-frames:v", "1", "-vf", "crop=270:80:0:390",
                                     "-filter_threads", "1", "-threads", "1", "-pix_fmt", "rgb24", "-f", "rawvideo", "pipe:1"], preview)
            rgb = list(zip(pixels[::3], pixels[1::3], pixels[2::3]))
            white = sum(r > 200 and g > 200 and b > 200 for r, g, b in rgb)
            self.assertGreater(sum(r > 180 and g < 80 and b < 80 for r, g, b in rgb), len(rgb) // 2)
            self.assertGreater(white, 100) if captioned else self.assertEqual(white, 0)
            for i, (r, g, b) in enumerate(rgb):
                if r > 200 and g > 200 and b > 200:
                    self.assertTrue(12 <= i % 270 < 258 and 6 <= i // 270 < 74)
        service.native(["/usr/bin/ffmpeg", "-v", "error", *service.input_args(), "-ss", "0.25", "-frames:v", "1", "-threads", "1", bundle / "caption-frame.png"], preview)
        artifact_dir = os.environ.get("VIDEO_TEST_ARTIFACTS")
        if artifact_dir:
            out = Path(artifact_dir) / "editing-review"
            __import__("shutil").copytree(bundle, out)
            __import__("shutil").copyfile(source, out / "synthetic-source.mp4")
        self.cli("delete", pid)
        self.assertEqual(self.request("GET", f"/v1/projects/{pid}/decisions")[0], 404)
        self.assertFalse(self.server.store.path(pid).exists())

    def test_caption_and_protected_crop_validation(self):
        metadata = {"width": 320, "height": 180, "sample_aspect_ratio": "1:1", "rotation": 0}
        base = self.decision()["plan"]
        self.assertEqual(service.edit_plan(base, 2, metadata), base)
        invalid = []
        for cue in ({"start_s": True, "end_s": 1, "text": "bad"},
                    {"start_s": 0, "end_s": 2, "text": "beyond output"},
                    {"start_s": 0, "end_s": .01, "text": "too short"},
                    {"start_s": 0, "end_s": 1, "text": "a" * 25},
                    {"start_s": 0, "end_s": 1, "text": "unsupported 中文"},
                    {"start_s": 0, "end_s": 1, "text": "bad\x00"},
                    {"start_s": 0, "end_s": 1, "text": "a\nb\nc"}):
            plan = copy.deepcopy(base); plan["captions"] = [cue]; invalid.append(plan)
        plan = copy.deepcopy(base); plan["captions"] *= 2; invalid.append(plan)
        for field, value in (("x", -2), ("width", 88), ("y", 9), ("height", 200), ("x", True)):
            plan = copy.deepcopy(base); plan["framing"]["crop"][field] = value; invalid.append(plan)
        plan = copy.deepcopy(base); plan["framing"]["protected_region"]["x"] = 20; invalid.append(plan)
        plan = copy.deepcopy(base); plan["framing"]["protected_region"]["height"] = 125; invalid.append(plan)
        plan = copy.deepcopy(base); plan["framing"]["filter"] = "movie=/etc/passwd"; invalid.append(plan)
        for plan in invalid:
            with self.assertRaises(service.Rejected):
                service.edit_plan(plan, 2, metadata)
        for changed in ({"rotation": 90}, {"sample_aspect_ratio": "4:3"}, {"rotation": None}, {"sample_aspect_ratio": None}):
            with self.assertRaises(service.Rejected):
                service.edit_plan(base, 2, {**metadata, **changed})

    def test_decision_http_validation_and_immutability(self):
        status, project = self.request("POST", "/v1/projects", self.source.read_bytes(), "video/mp4")
        self.assertEqual(status, 201)
        route = f"/v1/projects/{project['id']}/decisions"
        self.assertEqual(self.request("GET", route, auth=False)[0], 401)
        self.assertEqual(self.request("POST", route, json.dumps(self.decision()), auth=False)[0], 401)
        for mutate in (lambda d: d["transcript"]["words"][0].update(start_s=-1),
                       lambda d: d["transcript"]["words"][0].update(end_s=3),
                       lambda d: d["transcript"].update(provenance=""),
                       lambda d: d["plan"].update(filter="evil")):
            value = self.decision(); mutate(value)
            self.assertEqual(self.request("POST", route, json.dumps(value))[0], 422)
        saved = []
        for i in range(16):
            value = self.decision(); value["transcript"]["provenance"] = f"synthetic revision {i}"
            status, decision = self.request("POST", route, json.dumps(value))
            self.assertEqual(status, 201); saved.append(decision)
        self.assertEqual(self.request("POST", route, json.dumps(self.decision()))[0], 422)
        self.assertEqual(self.request("GET", route)[1]["decisions"], saved)
        self.assertEqual(self.request("POST", f"/v1/projects/{project['id']}/previews", json.dumps({"decision_id": "a" * 32}))[0], 404)
        self.assertEqual(self.request("GET", f"/v1/projects/{project['id']}/source")[1], self.source.read_bytes())
        self.request("DELETE", f"/v1/projects/{project['id']}")

    def test_decisions_survive_restart_and_legacy_schema(self):
        root = self.root / "decision-recovery"
        root.mkdir()
        with closing(sqlite3.connect(root / "state.sqlite3")) as db:
            db.executescript("CREATE TABLE projects(id TEXT PRIMARY KEY, metadata TEXT NOT NULL); CREATE TABLE jobs(id TEXT PRIMARY KEY, project TEXT NOT NULL, state TEXT NOT NULL, plan TEXT NOT NULL, result TEXT, error TEXT, created REAL NOT NULL);")
        store = service.Store(root)
        store.stop.set(); store.worker.join(timeout=2)
        project = store.create(io.BytesIO(self.source.read_bytes()), self.source.stat().st_size)
        decision = store.save_decision(project["id"], self.decision())
        job = store.submit(project["id"], {"decision_id": decision["id"]})
        store.close()
        store = service.Store(root)
        try:
            self.assertEqual(store.decisions(project["id"]), [decision])
            self.assertEqual(store.job(job["id"])["decision_id"], decision["id"])
            self.assertEqual(store.job(job["id"])["state"], "failed")
            store.delete(project["id"])
        finally:
            store.close()

    def test_artifact_auth_allowlist_and_hash_custody(self):
        _, project = self.request("POST", "/v1/projects", self.source.read_bytes(), "video/mp4")
        pid = project["id"]
        plan = {"segments": [{"start_s": .2, "end_s": 1, "reason": "synthetic"}]}
        _, job = self.request("POST", f"/v1/projects/{pid}/previews", json.dumps(plan))
        job = self.poll(job["id"])
        self.assertEqual(job["state"], "needs_review", job)
        name = next(iter(job["result"]["review"]["artifacts"]))
        route = f"/v1/jobs/{job['id']}/artifacts/"
        self.assertEqual(self.request("GET", route + name, auth=False)[0], 401)
        self.assertEqual(self.request("GET", route + "source.mp4")[0], 404)
        self.assertEqual(self.request("GET", route + "../source.mp4")[0], 404)
        self.assertEqual(self.request("GET", route + name)[0], 200)
        (self.server.store.path(pid) / name).write_bytes(b"changed")
        self.assertEqual(self.request("GET", route + name)[0], 409)
        self.request("DELETE", f"/v1/projects/{pid}")

    def test_review_failure_cleans_partial_files(self):
        _, project = self.request("POST", "/v1/projects", self.source.read_bytes(), "video/mp4")
        pid = project["id"]
        with patch.object(service, "review_artifacts", side_effect=service.Rejected("synthetic evidence failure")):
            _, job = self.request("POST", f"/v1/projects/{pid}/previews", json.dumps(self.decision()["plan"]))
            job = self.poll(job["id"])
        self.assertEqual(job["state"], "failed")
        self.assertIn("synthetic evidence failure", job["error"])
        self.assertFalse(list(self.server.store.path(pid).glob(job["id"] + "*")))
        self.assertEqual(self.request("GET", f"/v1/jobs/{job['id']}/preview")[0], 409)
        self.request("DELETE", f"/v1/projects/{pid}")


    def test_one_time_upload_url_project_list_and_upload_page(self):
        status, data = self.request("POST", "/v1/uploads", b"", auth=False)
        self.assertEqual(status, 401)
        status, ticket = self.request("POST", "/v1/uploads", b"")
        self.assertEqual(status, 201)
        self.assertTrue(ticket["path"].startswith("/v1/uploads/") and ticket["one_time"])
        body = self.source.read_bytes()
        status, project = self.request("POST", ticket["path"], body, "video/mp4", auth=False)
        self.assertEqual(status, 201, project)
        self.assertNotIn("normalization", project)  # H.264 CFR source keeps its original bytes
        status, again = self.request("POST", ticket["path"], body, "video/mp4", auth=False)
        self.assertEqual(status, 403)
        status, bogus = self.request("POST", "/v1/uploads/" + "x" * 43, body, "video/mp4", auth=False)
        self.assertEqual(status, 403)
        status, listing = self.request("GET", "/v1/projects")
        self.assertIn(project["id"], [p["id"] for p in listing["projects"]])
        status, page = self.request("GET", "/upload", auth=False)
        self.assertEqual(status, 200)
        self.assertIn(b'type="file"', page)
        self.assertNotIn(b"http", page.split(b"<script>")[1])  # no external assets
        self.request("DELETE", f"/v1/projects/{project['id']}")

    def test_hevc_and_vfr_sources_are_normalized_with_provenance(self):
        hevc, vfr = self.root / "hevc.mp4", self.root / "vfr.mp4"
        subprocess.run(["/usr/bin/ffmpeg", "-v", "error", "-y", "-i", str(self.source), "-c:v", "libx265", "-x265-params", "log-level=error:pools=1:frame-threads=1",
                        "-tag:v", "hvc1", "-c:a", "copy", str(hevc)], check=True, timeout=120)
        subprocess.run(["/usr/bin/ffmpeg", "-v", "error", "-y", "-i", str(self.source), "-vf", "setpts='if(lt(N,24),N/24/TB,(N*1.6)/24/TB)'",
                        "-fps_mode", "vfr", "-c:v", "libx264", "-threads", "1", "-c:a", "copy", str(vfr)], check=True, timeout=60)
        for path, reason in ((hevc, "HEVC video"), (vfr, "variable frame rate")):
            status, project = self.request("POST", "/v1/projects", path.read_bytes(), "video/mp4")
            self.assertEqual(status, 201, project)
            self.assertEqual(project["video_codec"], "h264")
            self.assertIn(reason, project["normalization"]["reasons"])
            self.assertEqual(project["normalization"]["frame_rate_mode"], "constant")
            self.assertEqual(project["original"]["sha256"], hashlib.sha256(path.read_bytes()).hexdigest())
            self.assertNotEqual(project["source_sha256"], project["original"]["sha256"])
            self.assertEqual(service.frame_rate_mode(self.server.store.path(project["id"]) / "source.mp4",
                                                     {"r_frame_rate": project["normalization"]["fps"]})[0], "constant")
            self.request("DELETE", f"/v1/projects/{project['id']}")

    def test_portrait_1080x1920_h264_passes_probe(self):
        # H.264 pads 1080 to 1088 coded columns; a strict 2073600 max_pixels rejected every
        # portrait 1080p source (including our own normalized iPhone 4K output).
        portrait = self.root / "portrait.mp4"
        subprocess.run(["/usr/bin/ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=1080x1920:rate=30",
                        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-t", "1", "-c:v", "libx264",
                        "-threads", "1", "-pix_fmt", "yuv420p", "-c:a", "aac", "-ac", "2", str(portrait)], check=True, timeout=60)
        meta = service.probe(portrait)
        self.assertEqual((meta["width"], meta["height"]), (1080, 1920))
        status, project = self.request("POST", "/v1/projects", portrait.read_bytes(), "video/mp4")
        self.assertEqual(status, 201, project)
        self.request("DELETE", f"/v1/projects/{project['id']}")

    def test_iphone_mov_hdr_upload_is_converted(self):
        # Like an iPhone .mov: QuickTime brand, HEVC 10-bit HLG HDR, 90-degree rotation, timecode data track.
        mov = self.root / "IMG_0001.mov"
        subprocess.run(["/usr/bin/ffmpeg", "-v", "error", "-y", "-i", str(self.source), "-t", "2", "-c:v", "libx265",
                        "-x265-params", "log-level=error:pools=1:frame-threads=1:colorprim=bt2020:transfer=arib-std-b67:colormatrix=bt2020nc",
                        "-pix_fmt", "yuv420p10le", "-color_primaries", "bt2020", "-color_trc", "arib-std-b67", "-colorspace", "bt2020nc",
                        "-tag:v", "hvc1", "-c:a", "aac", "-metadata:s:v", "rotate=90", "-timecode", "01:00:00:00", "-f", "mov", str(mov)],
                       check=True, timeout=120)
        self.assertEqual(mov.read_bytes()[8:12], b"qt  ")
        with self.assertRaisesRegex(service.Rejected, "ISO MP4"):
            service.mp4_structure(mov)  # the edit source itself stays MP4-only
        self.assertEqual(service.mp4_structure(mov, allow_mov=True), b"qt  ")
        status, project = self.request("POST", "/v1/projects", mov.read_bytes(), "video/quicktime")
        self.assertEqual(status, 201, project)
        reasons = " | ".join(project["normalization"]["reasons"])
        self.assertIn("QuickTime MOV container", reasons)
        self.assertIn("HDR (arib-std-b67)", reasons)
        self.assertEqual(project["video_codec"], "h264")
        src = self.server.store.path(project["id"]) / "source.mp4"
        self.assertIn(src.read_bytes()[8:12], (b"isom", b"mp42"))
        info = json.loads(subprocess.run(["/usr/bin/ffprobe", "-v", "error", "-show_entries", "stream=codec_type,color_transfer,width,height",
                                          "-of", "json", str(src)], capture_output=True, text=True, check=True).stdout)["streams"]
        self.assertEqual([s["codec_type"] for s in info], ["video", "audio"])
        self.assertEqual(info[0].get("color_transfer"), "bt709")
        self.request("DELETE", f"/v1/projects/{project['id']}")

    @staticmethod
    def _boxes(data, start, end, path=()):
        """(path, offset, kind) for every box, descending into the containers the service walks."""
        containers = {b"moov", b"trak", b"mdia", b"minf", b"stbl", b"dinf", b"edts"}
        pos = start
        while pos + 8 <= end:
            size, kind = int.from_bytes(data[pos:pos + 4], "big"), bytes(data[pos + 4:pos + 8])
            header = 8
            if size == 1:
                size, header = int.from_bytes(data[pos + 8:pos + 16], "big"), 16
            size = size or end - pos
            yield path + (kind,), pos, kind
            if kind in containers:
                yield from MediaTests._boxes(data, pos + header, pos + size, path + (kind,))
            pos += size

    def iphone_layout_mov(self, name, text_tracks, strip_dref=0):
        """Real-iPhone-like .mov: qt brand, HEVC 10-bit HLG video, AAC + a second (ALAC 4-channel, standing in for
        spatial APAC) audio track, a timecode track and several non-A/V metadata-style tracks; `strip_dref` of them
        lose their dinf/dref (renamed to a same-size 'free' box), like real iPhone metadata tracks without one."""
        srt = self.root / "meta.srt"
        srt.write_text("1\n00:00:00,000 --> 00:00:01,500\nmeta\n")
        mov = self.root / name
        cmd = ["/usr/bin/ffmpeg", "-v", "error", "-y", "-i", str(self.source),
               "-f", "lavfi", "-i", "sine=frequency=220:sample_rate=48000:duration=2"]
        for _ in range(text_tracks):
            cmd += ["-i", str(srt)]
        cmd += ["-map", "0:v", "-map", "1:a", "-map", "0:a"] + [x for i in range(text_tracks) for x in ("-map", f"{i + 2}:s")]
        cmd += ["-t", "2", "-c:v", "libx265",
                "-x265-params", "log-level=error:pools=1:frame-threads=1:colorprim=bt2020:transfer=arib-std-b67:colormatrix=bt2020nc",
                "-pix_fmt", "yuv420p10le", "-color_primaries", "bt2020", "-color_trc", "arib-std-b67", "-colorspace", "bt2020nc",
                "-tag:v", "hvc1", "-c:a:0", "alac", "-ac:a:0", "4", "-c:a:1", "aac", "-c:s", "mov_text",
                "-timecode", "01:00:00:00", "-f", "mov", str(mov)]
        subprocess.run(cmd, check=True, timeout=180)
        data = bytearray(mov.read_bytes())
        self.assertEqual(bytes(data[8:12]), b"qt  ")
        dinfs = [off for p, off, kind in self._boxes(data, 0, len(data)) if kind == b"dinf"]
        for off in dinfs[len(dinfs) - strip_dref:] if strip_dref else []:
            data[off + 4:off + 8] = b"free"  # same size: the track keeps its samples but has no dref
        mov.write_bytes(bytes(data))
        traks = sum(1 for p, _, kind in self._boxes(data, 0, len(data)) if kind == b"trak")
        drefs = sum(1 for p, _, kind in self._boxes(data, 0, len(data)) if kind == b"dref")
        return mov, traks, drefs

    def test_real_iphone_layout_many_tracks_imports(self):
        # 1 HEVC HLG video + 2 audio + timecode + 7 text/metadata tracks = 11 tracks (the old limit of 8 rejected this).
        mov, traks, drefs = self.iphone_layout_mov("IMG_5644-like.mov", text_tracks=7, strip_dref=3)
        self.assertEqual(traks, 11)
        self.assertEqual(drefs, 8)  # three metadata tracks without a data reference
        with self.assertRaisesRegex(service.Rejected, "ISO MP4"):
            service.mp4_structure(mov)  # strict MP4 check (the edit source) still rejects the original
        self.assertEqual(service.mp4_structure(mov, allow_mov=True), b"qt  ")
        status, project = self.request("POST", "/v1/projects", mov.read_bytes(), "video/quicktime")
        self.assertEqual(status, 201, project)
        reasons = " | ".join(project["normalization"]["reasons"])
        for want in ("QuickTime MOV container", "HDR (arib-std-b67)", "HEVC video", "streams (keeping one video and one audio)"):
            self.assertIn(want, reasons)
        self.assertEqual(project["original"]["streams"], 11)
        src = self.server.store.path(project["id"]) / "source.mp4"
        self.assertIn(src.read_bytes()[8:12], (b"isom", b"mp42"))
        self.assertEqual(service.mp4_structure(src), src.read_bytes()[8:12])  # converted source passes the strict check
        info = json.loads(subprocess.run(["/usr/bin/ffprobe", "-v", "error", "-show_entries",
                                          "stream=codec_type,codec_name,color_transfer,channels", "-of", "json", str(src)],
                                         capture_output=True, text=True, check=True).stdout)["streams"]
        self.assertEqual([(s["codec_type"], s["codec_name"]) for s in info], [("video", "h264"), ("audio", "aac")])
        self.assertEqual(info[0].get("color_transfer"), "bt709")
        self.request("DELETE", f"/v1/projects/{project['id']}")

    def test_movie_structure_rejection_names_rule_and_counts(self):
        mov, traks, drefs = self.iphone_layout_mov("too-many.mov", text_tracks=14)
        self.assertEqual(traks, 18)
        with self.assertRaises(service.Rejected) as caught:
            service.mp4_structure(mov, allow_mov=True)
        msg = str(caught.exception)
        self.assertIn("unsupported movie structure: 18 tracks (allowed 1..16)", msg)
        self.assertIn(f"18 tracks (max 16), {drefs} data references, ftyp=1 moov=1 mdat=1", msg)
        status, body = self.request("POST", "/v1/projects", mov.read_bytes(), "video/quicktime")
        self.assertEqual(status, 422)
        self.assertIn("18 tracks (allowed 1..16)", body["error"])
        # Every track losing its dref is named too.
        data = bytearray(mov.read_bytes())
        for _, off, kind in list(self._boxes(data, 0, len(data))):
            if kind == b"dinf":
                data[off + 4:off + 8] = b"free"
        nodref = self.root / "no-dref.mov"
        nodref.write_bytes(bytes(data))
        with self.assertRaisesRegex(service.Rejected, r"0 data references for 18 tracks \(need 1\.\.18\)"):
            service.mp4_structure(nodref, allow_mov=True)

    def media_root(self, name):
        media = self.root / name
        (media / "Videos").mkdir(parents=True)
        return media

    def test_media_list_import_and_path_safety(self):
        media = self.media_root("media-a")
        outside = self.root / "outside.mov"
        subprocess.run(["/usr/bin/ffmpeg", "-v", "error", "-y", "-i", str(self.source), "-c", "copy", "-f", "mov", str(outside)],
                       check=True, timeout=60)
        (media / "Videos" / "IMG_0002.MOV").write_bytes(outside.read_bytes())
        (media / "Videos" / "notes.txt").write_text("x")
        (media / "Videos" / "Trip").mkdir()
        (media / "Videos" / "Trip" / "clip.mp4").write_bytes(self.source.read_bytes())
        (media / "Videos" / "escape.mov").symlink_to(outside)
        (media / "Videos" / "linkdir").symlink_to(self.root)
        (media / "Videos" / "folder.mov").mkdir()
        os.mkfifo(media / "Videos" / "pipe.mov")
        with patch.object(service, "MEDIA_DIR", str(media)), patch.object(service, "MEDIA_REQUIRE_MOUNT", False):
            status, listing = self.request("GET", "/v1/media")
            self.assertEqual(status, 200, listing)
            self.assertEqual(sorted(f["path"] for f in listing["files"]), ["Videos/IMG_0002.MOV", "Videos/Trip/clip.mp4"])
            self.assertTrue(listing["media"]["readable"] and listing["media"]["writable"])
            status, sub = self.request("GET", "/v1/media?folder=Videos%2FTrip")
            self.assertEqual([f["path"] for f in sub["files"]], ["Videos/Trip/clip.mp4"])
            for bad, why in (("../outside.mov", "'..'"), ("Videos/../../outside.mov", "'..'"), ("/etc/passwd.mov", "absolute"),
                             ("Videos/escape.mov", "not a regular file"), ("Videos/linkdir/outside.mov", "symlink"),
                             ("Videos/folder.mov", "not a regular file"), ("Videos/pipe.mov", "not a regular file"),
                             ("Videos/notes.txt", "only video files"), ("", "give a file path"), ("Videos/a\nb.mov", "relative")):
                status, body = self.request("POST", "/v1/media/import", json.dumps({"path": bad}).encode())
                self.assertEqual(status, 422, (bad, body))
                self.assertIn(why, body["error"], bad)
            status, body = self.request("GET", "/v1/media?folder=..")
            self.assertEqual(status, 422, body)
            status, body = self.request("GET", "/v1/media?folder=Videos%2Flinkdir")
            self.assertEqual(status, 422, body)
            status, body = self.request("POST", "/v1/media/import", json.dumps({"path": "Videos/missing.mov"}).encode())
            self.assertEqual(status, 404)
            self.assertIn("Videos/missing.mov not found in Files", body["error"])
            before = (media / "Videos" / "IMG_0002.MOV").read_bytes()
            status, project = self.request("POST", "/v1/media/import", json.dumps({"path": "Videos/IMG_0002.MOV"}).encode())
            self.assertEqual(status, 201, project)
            self.assertEqual(project["imported_from"], "Videos/IMG_0002.MOV")
            self.assertEqual(project["source_name"], "IMG_0002.MOV")
            self.assertIn("QuickTime MOV container", project["normalization"]["reasons"])
            self.assertEqual((media / "Videos" / "IMG_0002.MOV").read_bytes(), before)  # the original is never changed
            self.assertEqual(project["original"]["sha256"], hashlib.sha256(before).hexdigest())
            self.assertFalse(list(self.server.store.root.glob("*.upload")))
            self.request("DELETE", f"/v1/projects/{project['id']}")

    def test_media_save_final_never_overwrites(self):
        media = self.media_root("media-b")
        final = self.root / "final-for-save.mp4"
        final.write_bytes(self.source.read_bytes())
        sha = hashlib.sha256(final.read_bytes()).hexdigest()
        with patch.object(service, "MEDIA_DIR", str(media)), patch.object(service, "MEDIA_REQUIRE_MOUNT", False):
            a = service.media_save_final(final, sha, "IMG_5644", "abcd1234")
            b = service.media_save_final(final, sha, "IMG_5644", "abcd1234")
            self.assertEqual(a["saved_to"], "Videos/Edited/IMG_5644-edited-abcd1234.mp4")
            self.assertEqual(b["saved_to"], "Videos/Edited/IMG_5644-edited-abcd1234-2.mp4")
            for r in (a, b):
                path = media / r["saved_to"]
                self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), sha)
                self.assertEqual(path.stat().st_mode & 0o777, 0o664)
                self.assertEqual(path.stat().st_uid, os.getuid())
            self.assertEqual(oct((media / "Videos" / "Edited").stat().st_mode & 0o777), "0o775")
            self.assertEqual(sorted(p.name for p in (media / "Videos" / "Edited").iterdir()),
                             ["IMG_5644-edited-abcd1234-2.mp4", "IMG_5644-edited-abcd1234.mp4"])  # no .partial left
            with self.assertRaisesRegex(service.Rejected, "hash changed"):
                service.media_save_final(final, "0" * 64, "IMG_5644", "abcd1234")
            self.assertEqual(len(list((media / "Videos" / "Edited").iterdir())), 2)
            self.assertEqual(service.media_save_final(final, sha, "../../evil/../x", "ffff0000")["name"], "x-edited-ffff0000.mp4")
            # Edited replaced by a symlink pointing outside: refused, nothing written outside.
            shutil.rmtree(media / "Videos" / "Edited")
            (media / "Videos" / "Edited").symlink_to(self.root)
            with self.assertRaisesRegex(service.Rejected, "symlink"):
                service.media_save_final(final, sha, "IMG_5644", "abcd1234")
            self.assertFalse(list(self.root.glob("IMG_5644-edited-*")))

    def test_media_missing_or_read_only_reports_fix_and_upload_still_works(self):
        with patch.object(service, "MEDIA_DIR", str(self.root / "no-such-media")), patch.object(service, "MEDIA_REQUIRE_MOUNT", False):
            status, caps = self.request("GET", "/v1/capabilities")
            self.assertEqual(status, 200)
            self.assertFalse(caps["media"]["present"])
            self.assertIn("not mounted", caps["media"]["fix"])
            status, body = self.request("GET", "/v1/media")
            self.assertEqual(status, 409)
            self.assertIn("not mounted", body["error"])
            status, body = self.request("POST", "/v1/media/import", json.dumps({"path": "Videos/a.mov"}).encode())
            self.assertEqual(status, 422)
            status, project = self.request("POST", "/v1/projects", self.source.read_bytes(), "video/mp4")
            self.assertEqual(status, 201, project)  # the upload API keeps working
            self.request("DELETE", f"/v1/projects/{project['id']}")
        # The image's own (unmounted) /media is never mistaken for the shared folder.
        self.assertFalse(service.media_status()["present"]) if not os.path.ismount(service.MEDIA_DIR) else None
        media = self.media_root("media-ro")
        os.chmod(media / "Videos", 0o555)
        os.chmod(media, 0o555)
        try:
            with patch.object(service, "MEDIA_DIR", str(media)), patch.object(service, "MEDIA_REQUIRE_MOUNT", False):
                st = service.media_status()
                if os.getuid() != 0:
                    self.assertTrue(st["readable"])
                    self.assertFalse(st["writable"])
                    self.assertIn("Videos -> Edited".replace("->", "→"), st["fix"])
                    status, body = self.request("POST", "/v1/media/save-final", json.dumps({"job": "0" * 32}).encode())
                    self.assertEqual(status, 409)
                    self.assertIn("cannot write", body["error"])
                status, listing = self.request("GET", "/v1/media")
                self.assertEqual(status, 200)  # reading still works
        finally:
            os.chmod(media, 0o755)
            os.chmod(media / "Videos", 0o755)

    def test_motion_submission_paths_plan_and_asset_upload(self):
        import motion
        import workflow
        status, project = self.request("POST", "/v1/projects", self.source.read_bytes(), "video/mp4")
        self.assertEqual(status, 201, project)
        pid = project["id"]
        beat = {"start": 0.5, "end": 1.5, "spoken_anchor": "a", "viewer_inference": "b", "visual_family": "diagram",
                "state_before": "c", "state_after": "d", "causal_action": "e", "caption_treatment": "suppress", "speaker_return": "f"}
        index = ('<img id="live"><script src="defleur/ledger.js"></script><script src="defleur/gsap.min.js"></script>'
                 '<script>window.renderFrame = (t) => {};</script>')
        post = lambda body: self.request("POST", f"/v1/projects/{pid}/motion", json.dumps(body).encode(), "application/json")
        good = {"files": {"index.html": index, "main.css": "body{margin:0}"}, "plan": {"beats": [beat]}}
        for bad_path in ("../x.html", "/etc/passwd", "defleur/ledger.js", "a/b/c/d/e.js", "x.exe", "Index.html", "locked-timeline.json"):
            status, err = post({**good, "files": {**good["files"], bad_path: "x"}})
            self.assertEqual(status, 422, (bad_path, err))
        status, err = post({**good, "files": {"index.html": index.replace("renderFrame", "render")}})
        self.assertEqual(status, 422)
        self.assertIn("renderFrame", err["error"])
        # Any valid style is accepted: renderFrame defined in an external JS file, remote URLs only warned (blocked at capture).
        status, ok = post({**good, "files": {"index.html": '<img id="live"><script src="defleur/ledger.js"></script><script src="app.js"></script>'
                                                         '<script src="https://cdn.example/x.js"></script>',
                                             "app.js": "async function renderFrame(t) {}\nwindow.renderFrame = renderFrame;"}})
        self.assertEqual(status, 201, ok)
        self.assertTrue(any("remote" in w for w in ok["warnings"]))
        status, err = post({**good, "plan": {"beats": [{**beat, "causal_action": ""}]}})
        self.assertEqual(status, 422)
        status, err = post({**good, "plan": {"beats": [{**beat, "caption_treatment": "show"}], "caption_suppress": [{"start": 0.6, "end": 1.0, "reason": "r"}]}})
        self.assertEqual(status, 422)  # James' encode.py rule: suppression only inside a 'suppress' beat
        status, err = post({**good, "files": {**good["files"], "assets/x.png": {"base64": "aGVsbG8="}}})
        self.assertEqual(status, 422)  # not a real PNG
        status, err = post({**good, "plan": {"beats": [beat], "inserts": [{"start": 2, "end": 3, "asset": "assets/missing.mp4", "reason": "r"}]}})
        self.assertEqual(status, 422)
        status, st = post({**good, "plan": {"beats": [beat], "caption_suppress": [{"start": 0.6, "end": 1.0, "reason": "chart says it"}]}})
        self.assertEqual(status, 201, st)
        self.assertTrue(st["submitted"])
        first = st["composition_sha256"]
        # Asset upload: one-time URL bound to one project path; bytes checked by magic.
        status, ticket = self.request("POST", f"/v1/projects/{pid}/asset-uploads", json.dumps({"path": "assets/clip.mp4"}).encode(), "application/json")
        self.assertEqual(status, 201, ticket)
        status, err = self.request("POST", ticket["path"], b"\x00" * 64, "application/octet-stream", auth=False)
        self.assertEqual(status, 422)  # not an MP4; ticket consumed
        status, ticket = self.request("POST", f"/v1/projects/{pid}/asset-uploads", json.dumps({"path": "assets/clip.mp4"}).encode(), "application/json")
        status, up = self.request("POST", ticket["path"], self.source.read_bytes(), "application/octet-stream", auth=False)
        self.assertEqual(status, 201, up)
        status, again = self.request("POST", ticket["path"], self.source.read_bytes(), "application/octet-stream", auth=False)
        self.assertEqual(status, 403)
        status, err = self.request("POST", f"/v1/projects/{pid}/asset-uploads", json.dumps({"path": "main.js"}).encode(), "application/json")
        self.assertEqual(status, 422)
        plan = {"beats": [beat], "inserts": [{"start": 2.0, "end": 3.0, "asset": "assets/clip.mp4", "fit": "cover", "reason": "B-roll"}]}
        # wizard-os#1234: images only (no drawn beat) is a valid composition; no beat and no insert is not.
        status, err = post({**good, "plan": {"beats": []}})
        self.assertEqual(status, 422, err)
        status, st = post({**good, "plan": {"beats": [], "inserts": plan["inserts"]}})
        self.assertEqual(status, 201, st)
        self.assertEqual((st["beats"], st["inserts"]), (0, 1))
        self.assertEqual(workflow._proof_indices(96, 24.0, 4.0, {"beats": [], "inserts": plan["inserts"]}), [0, 6, 95])
        # James' validate_project.py needs a visual beat: an inserts-only plan is checked with each insert stated as one
        vwork = self.root / "v1234.work"
        vwork.mkdir()
        (vwork / "crop-ledger.json").write_text("{}")
        vroot = workflow._validation_root(vwork, {"beats": [], "inserts": plan["inserts"]})
        stated = json.loads((vroot / "visual-plan.json").read_text())["beats"]
        self.assertEqual([(b["start"], b["end"], b["caption_treatment"]) for b in stated], [(2.0, 3.0, "show")])
        self.assertTrue(all(b[k] for b in stated for k in motion.BEAT_FIELDS))
        self.assertTrue((vroot / "crop-ledger.json").is_file())
        self.assertEqual(workflow._validation_root(vwork, plan), vwork)          # a plan with beats is checked as it is
        status, st = post({**good, "plan": plan})
        self.assertEqual(status, 201, st)
        self.assertIn("assets/clip.mp4", [f["path"] for f in st["files"]])  # uploaded media survives a resubmission
        self.assertNotEqual(st["composition_sha256"], first)
        # Base-frame map: inserts replace source frames with insert ids inside their window only.
        edit = {"fps": "24/1", "frames": 96, "duration": 4.0, "source_frame_indices": list(range(96))}
        ids, windows = motion.base_map(edit, plan)
        self.assertEqual(ids[47], 47)
        self.assertTrue(all(ids[f] >= motion.INSERT_BASE for f in range(48, 72)))
        self.assertEqual(ids[72], 72)
        self.assertEqual(windows[0]["frames"], 24)
        js = motion.ledger_js(edit, plan, ids, (1080, 1920))
        self.assertIn("window.sourceFrameForOutputFrame", js)
        self.assertEqual(workflow._proof_indices(96, 24.0, 4.0, plan)[:3], [0, 6, 12])
        status, st = self.request("DELETE", f"/v1/projects/{pid}/motion")
        self.assertFalse(st["submitted"])
        self.request("DELETE", f"/v1/projects/{pid}")

    def test_proof_frame_outputs_run_without_pillow_in_service_python(self):
        """Regression: the service process (/usr/bin/python3) has no Pillow; capture outputs must use venv helpers."""
        import importlib.util
        import workflow
        self.assertIsNone(importlib.util.find_spec("PIL"))  # this suite runs under the service interpreter
        work = self.root / "cap-work"
        out = self.root / "cap-out"
        (work / "proof-raw").mkdir(parents=True)
        out.mkdir()
        indices = [0, 3, 6, 9, 12, 15, 18, 21, 24, 27]
        for f in indices:
            subprocess.run(["/usr/bin/ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"color=c=0x{f * 9:02x}4060:s=1080x1920",
                            "-frames:v", "1", str(work / "proof-raw" / f"{f:06d}.jpg")], check=True, timeout=60)
        (work / "capture-proof.json").write_text(json.dumps({"fps": "30/1", "indices": indices, "frame_count": len(indices),
            "geometry": [{"frame": f, "mode": "live", "captionSuppressed": False} for f in indices]}))
        ctx = workflow.Ctx(out, service.native, None, time.monotonic() + 120)
        frames = workflow._capture_outputs(ctx, work, "proof", 30.0)
        self.assertEqual(len(frames), 8)
        for row in frames:
            self.assertEqual((out / row["image"]).read_bytes()[:4], b"\x89PNG")
        self.assertEqual((out / "proof-sheet.png").read_bytes()[:4], b"\x89PNG")

    def test_cut_regions_match_assembly_with_adjacent_and_overlapping_cuts(self):
        """Regions must retain exactly what assemble_pcm kept, even for words crossing cut edges (James' speech_cut_audit rule)."""
        from editing import cut_regions
        sr = 48000
        # Cuts as the app merges them: 1.0-1.5 and 1.5-1.8 (adjacent) and 3.2-3.9 overlapping 3.6-4.1 -> blocks between.
        bounds = [(0, round(1.0 * sr)), (round(1.8 * sr), round(3.2 * sr)), (round(4.1 * sr), round(6.0 * sr))]
        blocks = [{"start_s": a / sr, "end_s": b / sr} for a, b in bounds]
        words = [{"word": "a", "start": 0.2, "end": 0.6}, {"word": "edge", "start": 0.8, "end": 1.1},   # crosses a cut start (mostly kept)
                 {"word": "um", "start": 1.3, "end": 1.45}, {"word": "b", "start": 1.75, "end": 2.1},   # um inside; b crosses an end
                 {"word": "c", "start": 3.0, "end": 3.3}, {"word": "d", "start": 4.0, "end": 4.6}, {"word": "e", "start": 5.0, "end": 5.4}]
        regions, removed, kept = cut_regions(words, blocks, 6.0)
        for r in regions:  # replicate speech_cut_audit.py's coverage arithmetic
            overlaps = sorted((max(r["start_s"], b["start_s"]), min(r["end_s"], b["end_s"])) for b in blocks
                              if b["start_s"] < r["end_s"] and b["end_s"] > r["start_s"])
            retained = sum(h - l for l, h in overlaps)
            wanted = r["end_s"] - r["start_s"] if r["mode"] == "keep" else 0.0
            self.assertLess(abs(retained - wanted), 1e-6, r)
        self.assertEqual(removed, ["um"])
        self.assertEqual(kept, ["a", "edge", "b", "c", "d", "e"])
        self.assertEqual(sum(1 for r in regions if r["mode"] == "drop" and "word" not in r), 2)

    def test_word_alignment_on_long_repetitive_transcript(self):
        from editing import align_words
        loop = "hello this is a short test of the video editor the filler word should be removed cleanly and the pause shortened".split()
        a = loop * 20
        b = a[:137] + a[138:]  # one word dropped deep inside a repetition
        self.assertEqual(align_words(a, b), ([a[137]], []))
        self.assertEqual(align_words(a, a), ([], []))
        c = a[:50] + ["extra"] + a[50:]
        self.assertEqual(align_words(a, c), ([], ["extra"]))

    def _speechy_wav(self, path, plan, rate=48000):
        """Synthesize PCM: 'tone' parts are voiced, harmonically rich, amplitude-modulated (speech-like); 'quiet' is low noise."""
        import math, random, struct
        rnd = random.Random(7)
        out = bytearray()
        for kind, secs in plan:
            for i in range(int(secs * rate)):
                t = i / rate
                if kind == "tone":
                    env = 0.55 + 0.45 * math.sin(2 * math.pi * 4 * t)
                    v = env * sum(math.sin(2 * math.pi * 140 * k * t) / k for k in range(1, 6)) * 0.18
                elif kind == "steady":  # voiced with no dips at all (connected speech with no gap between words)
                    v = sum(math.sin(2 * math.pi * 140 * k * t) / k for k in range(1, 6)) * 0.18
                elif kind == "hiss":  # quiet sibilant tail, ~20 dB below the voiced parts
                    v = rnd.uniform(-1, 1) * 0.03
                else:
                    v = rnd.uniform(-1, 1) * 0.0008
                out += struct.pack("<h", max(-32767, min(32767, int(v * 32767))))
        with wave.open(str(path), "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(rate); w.writeframes(bytes(out))

    def _envelope(self, plan):
        with tempfile.TemporaryDirectory() as d:
            wav, out = Path(d) / "a.wav", Path(d) / "e.json"
            self._speechy_wav(wav, plan)
            py = "/opt/venv/bin/python" if Path("/opt/venv/bin/python").exists() else sys.executable
            subprocess.run([py, "-I", str(Path(service.__file__).with_name("energy.py")), str(wav), str(out)], check=True,
                           capture_output=True)
            return json.loads(out.read_text())

    def test_pause_screen_never_proposes_a_gap_with_untranscribed_speech(self):
        from editing import candidates_from, cut_sound_check
        # 0-2 s sentence A, 2-3 s silence, 3-5 s sentence B (ASR omits it), 5-6 s silence, 6-8 s sentence C.
        env = self._envelope([("tone", 2), ("quiet", 1), ("tone", 2), ("quiet", 1), ("tone", 2)])
        a = [{"word": w, "start": 0.1 + 0.45 * i, "end": 0.45 + 0.45 * i} for i, w in enumerate("this is sentence one".split())]
        c = [{"word": w, "start": 6.1 + 0.45 * i, "end": 6.45 + 0.45 * i} for i, w in enumerate("and sentence three".split())]
        a[-1]["end"] = 1.95; c[-1]["end"] = 7.95
        cands, proposed, review, screen = candidates_from(a + c, 8.0, env)
        self.assertTrue(screen["measured"])
        self.assertGreater(screen["speech_level_dbfs"], -30)
        for p in proposed:  # nothing proposed may overlap the skipped sentence B
            self.assertFalse(p["start_s"] < 5.0 and p["end_s"] > 3.0, proposed)
        self.assertEqual(len(review), 1, review)
        self.assertLessEqual(review[0]["start_s"], 3.0)
        self.assertGreaterEqual(review[0]["end_s"], 5.0)
        self.assertGreater(review[0]["speech_like_s"], 1.5)
        self.assertIn("not proposed", review[0]["note"])
        # A genuinely silent gap is still proposed.
        env2 = self._envelope([("tone", 2), ("quiet", 2), ("tone", 2)])
        w2 = [{"word": "hello", "start": 0.2, "end": 1.95}, {"word": "again", "start": 4.05, "end": 5.9}]
        _, proposed2, review2, _ = candidates_from(w2, 6.0, env2)
        self.assertEqual(review2, [])
        self.assertTrue(any(p["start_s"] >= 1.95 and p["end_s"] <= 4.05 and p["end_s"] - p["start_s"] > 1.5 for p in proposed2), proposed2)
        # A quiet word tail (sibilant) after the aligned word end is kept: the cut starts past it.
        env3 = self._envelope([("tone", 1.5), ("hiss", 0.2), ("quiet", 1.3), ("tone", 1.5)])
        w3 = [{"word": "pots", "start": 0.2, "end": 1.45}, {"word": "next", "start": 3.05, "end": 4.4}]
        _, proposed3, review3, _ = candidates_from(w3, 4.5, env3)
        mid = [p for p in proposed3 if 1.45 < p["start_s"] < 3.0]
        self.assertEqual(len(mid), 1, proposed3)
        self.assertGreaterEqual(mid[0]["start_s"], 1.75, mid)  # tail ends at 1.70 s; +0.1 s margin (frame rounding)
        self.assertLessEqual(mid[0]["end_s"], 3.05 - 0.1 + 1e-6, mid)  # EDGE_GUARD_S (0.1 s since wizard-os#1078)
        # apply_cuts' check measures hand-written cuts too; the override flag is explicit.
        hand = [{"start_s": 2.5, "end_s": 5.5}]
        r = cut_sound_check(hand, env, a + c)
        self.assertFalse(r["pass"])
        self.assertRegex(r["failures"][0], r"cut 2\.50-5\.50 s contains about [12]\.\d s of speech-like audio")
        self.assertTrue(cut_sound_check([{**hand[0], "owner_approved_sound": True}], env, a + c)["pass"])
        self.assertTrue(cut_sound_check([{"start_s": 2.1, "end_s": 2.9}], env, a + c)["pass"])
        # A cut over a transcribed word is speech the transcript explains; the word-loss check owns it, not this one.
        self.assertTrue(cut_sound_check([{"start_s": 0.5, "end_s": 1.0}], env, a + c)["pass"])

    def test_pause_over_035_s_is_shortened_to_a_beat_of_about_02_s(self):
        """wizard-os#1078: a 1 s pause kept 0.33 s and a 0.4 s pause wasn't touched; a Short wants a 0.15-0.25 s beat."""
        from editing import PAUSE_S, candidates_from
        self.assertLessEqual(PAUSE_S, 0.35)
        env = self._envelope([("tone", 1.5), ("quiet", 1.0), ("tone", 1.5), ("quiet", 0.45), ("tone", 1.5)])
        words = [{"word": "first", "start": 0.05, "end": 1.5}, {"word": "second.", "start": 2.5, "end": 4.0},
                 {"word": "third", "start": 4.45, "end": 5.95}]
        _, proposed, review, _ = candidates_from(words, 6.0, env)
        self.assertEqual(review, [])
        one = [p for p in proposed if 1.5 <= p["start_s"] and p["end_s"] <= 2.5]
        short = [p for p in proposed if 4.0 <= p["start_s"] and p["end_s"] <= 4.45]
        self.assertEqual(len(one), 1, proposed)
        self.assertEqual(len(short), 1, proposed)
        for gap, (cut,) in ((1.0, one), (0.45, short)):
            kept = gap - (cut["end_s"] - cut["start_s"])
            self.assertGreaterEqual(kept, 0.15, (gap, cut))
            self.assertLessEqual(kept, 0.25 + 0.02, (gap, cut))  # 10 ms envelope frames

    def test_word_removals_are_placed_inside_neighbours_and_close_the_pause(self):
        """apply_cuts(remove_words=...): language-level removals (filler 'like', a false start) are cut without touching
        the neighbouring words, and the pause around them closes to the same ~0.2 s beat (wizard-os#1078)."""
        from editing import word_removal_cuts
        env = self._envelope([("tone", 1.0), ("quiet", 0.1), ("tone", 0.3), ("quiet", 0.6), ("tone", 1.0)])
        words = [{"word": "we", "start": 0.0, "end": 1.0}, {"word": "like,", "start": 1.1, "end": 1.4},
                 {"word": "notice", "start": 2.0, "end": 3.0}]
        (cut,), skipped = word_removal_cuts(words, [{"first": 1, "last": 1, "reason": "filler like"}], 3.0, env)
        self.assertEqual(skipped, [])
        self.assertGreaterEqual(cut["start_s"], 1.0)              # never into "we"
        self.assertLessEqual(cut["end_s"], 2.0)                   # never into "notice"
        self.assertLessEqual(cut["start_s"], 1.1)                 # the whole "like" goes
        self.assertGreater(cut["end_s"], 1.8)                     # and most of the 0.6 s pause after it
        self.assertIn("filler like", cut["reason"])
        self.assertEqual(cut["words"], [1, 1])
        no_env, _ = word_removal_cuts(words, [{"first": 1, "last": 1, "reason": "x"}], 3.0)
        self.assertTrue(1.0 < no_env[0]["start_s"] <= 1.08 and 1.42 <= no_env[0]["end_s"] < 2.0, no_env)
        for bad, msg in (([{"first": 5, "last": 5, "reason": "x"}], "word indexes"), ([{"first": 1, "last": 1}], "reason"),
                         ([{"first": 0, "last": 0, "reason": "x"}, {"first": 0, "last": 1, "reason": "y"}], "overlaps"),
                         ("x", "list")):
            with self.assertRaisesRegex(ValueError, msg):
                word_removal_cuts(words, bad, 3.0)

    def test_a_late_aligned_word_is_cut_from_its_real_onset_and_a_leftover_is_reported(self):
        """The real Short: alignment put a tag "right?" 0.15 s late, so a cut from its aligned start left "ri-" in the edit
        and the re-transcription still heard it (wizard-os#1078). The cut follows the sound to the word's real onset."""
        from editing import removed_still_heard, word_removal_cuts, cut_sound_check
        # 0-1.0 "them," | 1.0-1.2 quiet | 1.2-1.5 "right?" (aligned 1.35-1.5) | 1.5-2.5 quiet | 2.5-3.5 "like"
        env = self._envelope([("tone", 1.0), ("quiet", 0.2), ("tone", 0.3), ("quiet", 1.0), ("tone", 1.0)])
        words = [{"word": "them,", "start": 0.0, "end": 1.0}, {"word": "right?", "start": 1.35, "end": 1.5},
                 {"word": "Like", "start": 2.5, "end": 3.5}]
        (cut,), _ = word_removal_cuts(words, [{"first": 1, "last": 1, "reason": "tag"}], 3.5, env)
        self.assertLessEqual(cut["start_s"], 1.2, cut)       # from the real onset, not the aligned 1.35
        self.assertGreaterEqual(cut["start_s"], 1.0, cut)    # never into "them,"
        self.assertLessEqual(cut["end_s"], 2.5, cut)
        kept_beat = (cut["start_s"] - 1.0) + (2.5 - cut["end_s"])
        self.assertLessEqual(kept_beat, 0.25 + 0.03, cut)    # the pauses on both sides close to one ~0.2 s beat
        # The sound check counts the removed word's own (misaligned) sound as explained, not as untranscribed speech.
        self.assertTrue(cut_sound_check([cut], env, words)["pass"])
        # A leftover: the edit still hears "right" at the splice although no kept word there is "right".
        blocks = [{"start_s": 0.0, "end_s": 1.3}, {"start_s": 2.4, "end_s": 3.5}]
        kept = [{"word": "them,", "start": 0.0, "end": 1.0, "index": 0}, {"word": "Like", "start": 2.5, "end": 3.5, "index": 2}]
        heard = [{"word": "them", "start": 0.1, "end": 0.9}, {"word": "right", "start": 1.2, "end": 1.3}, {"word": "like", "start": 1.4, "end": 2.3}]
        wc = [{"start_s": 1.3, "end_s": 2.4, "words": [1, 1]}]
        self.assertEqual([r["word"] for r in removed_still_heard(wc, words, kept, blocks, heard)], ["right"])
        self.assertEqual(removed_still_heard(wc, words, kept, blocks, [heard[0], heard[2]]), [])

    def test_a_kept_word_the_short_window_does_not_hear_fails_the_cut(self):
        """wizard-os#1244: the cut of "right?" ate "Because"; the whole-edit pass still read "victim because we're" (filled
        in from context) and the gate passed. The kept words right next to a removal must be heard in its short window."""
        from editing import splice_kept_missing, splice_windows, removed_by_cut
        words = [{"word": "the", "start": 5.9, "end": 6.0}, {"word": "victim,", "start": 6.0, "end": 6.45},
                 {"word": "right?", "start": 6.62, "end": 6.78}, {"word": "Because", "start": 6.78, "end": 6.92},
                 {"word": "we're", "start": 7.24, "end": 7.4}, {"word": "seeing", "start": 7.4, "end": 7.7}]
        cuts = [{"start_s": 6.485, "end_s": 6.825, "reason": "tag ('right?')"}]
        blocks = [{"start_s": 0.0, "end_s": 6.485}, {"start_s": 6.825, "end_s": 20.0}]
        win = splice_windows(removed_by_cut(words, cuts), blocks, 19.0)[0]
        kept = [{"word": w["word"], "start": w["start"], "end": w["end"], "index": i} for i, w in enumerate(words) if i != 2]
        rows = splice_kept_missing(win, kept, blocks, ["as", "the", "victim", "we're", "seeing"])
        self.assertEqual([(r["word"], r["source_index"]) for r in rows], [("Because", 3)])
        self.assertIn("short-window", rows[0]["basis"])
        self.assertEqual(splice_kept_missing(win, kept, blocks, ["the", "victims", "because", "we're", "seeing"]), [])

    def test_a_removed_tag_is_listened_for_on_a_short_window_at_its_splice(self):
        """wizard-os#1175: on Company a cut over a 'right?' squeezed by alignment to 0.16 s (inside its 0.35 s of sound)
        passed every check: the whole-edit ASR ran it into its neighbours. Each word-level cut's splice is listened to
        again over a short window (whisper over 1 s each side), and a removed word heard there is still heard."""
        from editing import removed_by_cut, splice_still_heard, splice_windows, SPLICE_PAD_S
        words = [{"word": "about", "start": 24.2, "end": 24.5}, {"word": "you,", "start": 24.5, "end": 24.7},
                 {"word": "right?", "start": 24.76, "end": 24.92}, {"word": "The", "start": 25.1, "end": 25.2},
                 {"word": "other", "start": 25.2, "end": 25.5}, {"word": "um", "start": 27.0, "end": 27.2},
                 {"word": "person", "start": 27.4, "end": 27.8}]
        cuts = [{"start_s": 24.76, "end_s": 24.92, "reason": "tag ('right?')"},       # the squeezed loose cut
                {"start_s": 26.9, "end_s": 27.3, "reason": "filler"},
                {"start_s": 30.0, "end_s": 31.0, "reason": "long pause"}]               # removes no word: not checked
        rem = removed_by_cut(words, cuts)
        self.assertEqual([(c["reason"], idx) for c, idx in rem], [("tag ('right?')", [2]), ("filler", [5])])
        blocks = [{"start_s": 0.0, "end_s": 24.76}, {"start_s": 24.92, "end_s": 26.9}, {"start_s": 27.3, "end_s": 30.0},
                  {"start_s": 31.0, "end_s": 40.0}]
        wins = splice_windows(rem, blocks, 39.0)
        self.assertEqual(len(wins), 1)                                 # splices at 24.76 and 26.74 edited: one window
        self.assertAlmostEqual(wins[0][0], 24.76 - SPLICE_PAD_S, places=3)
        self.assertAlmostEqual(wins[0][1], 26.74 + SPLICE_PAD_S, places=3)
        self.assertEqual(len(wins[0][2]), 2)
        kept = [{"word": w["word"], "start": w["start"], "end": w["end"], "index": i} for i, w in enumerate(words) if i not in (2, 5)]
        win = [w for w in wins if any(c["reason"].startswith("tag") for c, _i, _a in w[2])][0]
        rows = splice_still_heard(win, words, kept, blocks, ["about", "you", "right?", "The", "other"])
        self.assertEqual([(r["word"], r["words"], r["source_cut"]) for r in rows], [("right", [2, 2], [24.76, 24.92])])
        self.assertIn("short-window", rows[0]["basis"])
        self.assertEqual(splice_still_heard(win, words, kept, blocks, ["about", "you", "The", "other"]), [])
        # a link word the recogniser puts at a splice ("about you and when") is not a leftover of a removed "And"
        joint = [(cuts[0], [2, 3], 24.76)]
        self.assertEqual(splice_still_heard([23.76, 25.76, joint], words, kept, blocks, ["about", "you", "the", "other"]), [])
        # a word cut named by remove_words belongs to its cut even when its alignment sits outside it
        late = [{"start_s": 24.7, "end_s": 25.0, "reason": "tag"}]
        moved = [dict(w) for w in words]
        moved[2].update(start=25.0, end=25.08)
        self.assertEqual(removed_by_cut(moved, late), [])
        self.assertEqual([idx for _c, idx in removed_by_cut(moved, late, {2: late[0]})], [[2]])

    def test_an_insert_held_to_the_reported_end_is_inside_the_timeline(self):
        """wizard-os#1175: apply_cuts reported 44.039 s for a 44.038667 s edit; an image held to 44.039 s failed capture."""
        import motion
        plan = {"beats": [{"start": 1.0, "end": 2.0, **{k: "x" for k in motion.BEAT_FIELDS}, "caption_treatment": "show"}],
                "inserts": [{"start": 40.0, "end": 44.039, "asset": "assets/a.mp4", "reason": "held ending"}]}
        out = motion.validate_plan(plan, 44.038667, {"assets/a.mp4"})
        self.assertEqual(out["inserts"][0]["end"], 44.038667)
        plan["inserts"][0]["end"] = 44.041                                  # more than the rounding: still refused
        with self.assertRaisesRegex(motion.Rejected, "inside the edited timeline"):
            motion.validate_plan(plan, 44.038667, {"assets/a.mp4"})

    def test_an_early_aligned_removal_never_cuts_into_the_neighbours_vowel(self):
        """The tester's false start 'that's, it's like': alignment ended 'think' at 6.80 s while its vowel ran to 6.85 s, and
        the cut started inside it (clipping the 'k'). The cut now starts in the quiet gap; with no quiet point it is a hard cut
        over the word, never into its neighbours (wizard-os#1175)."""
        from editing import edge_in_sound, word_removal_cuts
        # 0-1.05 "think" (aligned to 0.0-1.0) | 1.05-1.15 quiet | 1.15-1.5 "that's," | 1.5-2.0 quiet | 2.0-3.0 "we"
        env = self._envelope([("tone", 1.05), ("quiet", 0.1), ("tone", 0.35), ("quiet", 0.5), ("tone", 1.0)])
        words = [{"word": "think", "start": 0.0, "end": 1.0}, {"word": "that's,", "start": 1.0, "end": 1.45},
                 {"word": "we", "start": 2.0, "end": 3.0}]
        (cut,), skipped = word_removal_cuts(words, [{"first": 1, "last": 1, "reason": "false start"}], 3.0, env)
        self.assertEqual(skipped, [])
        self.assertGreaterEqual(cut["start_s"], 1.05, cut)   # after the vowel of "think" ends
        self.assertLessEqual(cut["start_s"], 1.15, cut)      # and before "that's" starts
        self.assertFalse(edge_in_sound(env, cut["start_s"], words=words), cut)
        self.assertFalse(edge_in_sound(env, cut["end_s"], words=words), cut)
        # Connected speech with no dip at all between the words: wizard-os#1175 (the word was kept and heard in every
        # Short) - the removal is a hard cut over the word, never into its neighbours' aligned spans, marked as such.
        env2 = self._envelope([("tone", 0.5), ("steady", 2.0), ("tone", 0.5)])
        words2 = [{"word": "a", "start": 0.0, "end": 1.0}, {"word": "like", "start": 1.0, "end": 2.0}, {"word": "b", "start": 2.0, "end": 3.0}]
        cuts2, skipped2 = word_removal_cuts(words2, [{"first": 1, "last": 1, "reason": "filler"}], 3.0, env2)
        self.assertEqual(skipped2, [])
        self.assertEqual((cuts2[0]["start_s"], cuts2[0]["end_s"]), (1.01, 1.99))
        self.assertTrue(cuts2[0]["no_quiet_point"])
        self.assertTrue(edge_in_sound(env2, 1.0, words=words2))
        # A squeezed alignment (0.16 s of a 0.35 s word) is widened to where its sound can be, up to the neighbours.
        words3 = [{"word": "you,", "start": 0.0, "end": 0.95}, {"word": "right?", "start": 1.1, "end": 1.26},
                  {"word": "The", "start": 1.6, "end": 3.0}]
        env3 = self._envelope([("tone", 0.5), ("steady", 2.0), ("tone", 0.5)])
        (cut3,), _ = word_removal_cuts(words3, [{"first": 1, "last": 1, "reason": "tag"}], 3.0, env3)
        self.assertLessEqual(cut3["start_s"], 0.97)
        self.assertGreaterEqual(cut3["start_s"], 0.96)
        self.assertGreaterEqual(cut3["end_s"], 1.5)
        self.assertLessEqual(cut3["end_s"], 1.59)

    def test_assembled_splices_get_a_short_declick_ramp(self):
        """wizard-os#1078: a hard sample splice clicks; each side of a splice fades over 5 ms, nothing else changes."""
        import array, struct, workflow
        with tempfile.TemporaryDirectory() as d:
            wav = Path(d) / "e.wav"
            with wave.open(str(wav), "wb") as w:
                w.setnchannels(1); w.setsampwidth(2); w.setframerate(48000); w.writeframes(struct.pack("<h", 10000) * 48000)
            segs = [{"start_sample": 0, "end_sample": 24000, "output_start_sample": 0, "output_end_sample": 24000},
                    {"start_sample": 30000, "end_sample": 54000, "output_start_sample": 24000, "output_end_sample": 48000}]
            rows = workflow.declick(wav, segs)
            with wave.open(str(wav)) as w:
                self.assertEqual(w.getnframes(), 48000)
                data = array.array("h", w.readframes(48000))
        self.assertEqual(rows, [{"output_sample": 24000, "output_s": 0.5, "ramp_samples": 240}])
        self.assertEqual(data[23759], 10000)                 # untouched before the ramp
        self.assertLess(abs(data[23999]), 100)               # faded out at the splice
        self.assertLess(abs(data[24000]), 100)               # faded in after it
        self.assertEqual(data[24240], 10000)                 # untouched after the ramp
        self.assertEqual(sum(1 for x in data if x != 10000), 479)  # the ramp in reaches full gain on its last sample

    def test_a_hard_cut_asked_with_crossfade_ms_is_crossfaded_not_declicked(self):
        """wizard-os#1244: a tag run into the next word can only be cut through sound. Its splice gets an equal-power
        crossfade (the source played on past the kept span's end, faded under the source played before the next kept
        span), the edit keeps its length, and every other splice still gets the 5 ms de-click."""
        import array, math, struct, workflow
        rate = 48000
        with tempfile.TemporaryDirectory() as d:
            src, wav = Path(d) / "s.wav", Path(d) / "e.wav"
            tone = [int(8000 * math.sin(2 * math.pi * 200 * i / rate)) for i in range(rate * 2)]
            with wave.open(str(src), "wb") as w:
                w.setnchannels(1); w.setsampwidth(2); w.setframerate(rate); w.writeframes(struct.pack(f"<{len(tone)}h", *tone))
            segs = [{"start_s": 0.0, "end_s": 0.5, "start_sample": 0, "end_sample": 24000, "output_start_sample": 0, "output_end_sample": 24000},
                    {"start_s": 0.75, "end_s": 1.0, "start_sample": 36000, "end_sample": 48000, "output_start_sample": 24000, "output_end_sample": 36000},
                    {"start_s": 1.5, "end_s": 2.0, "start_sample": 72000, "end_sample": 96000, "output_start_sample": 36000, "output_end_sample": 60000}]
            edited = tone[0:24000] + tone[36000:48000] + tone[72000:96000]
            with wave.open(str(wav), "wb") as w:
                w.setnchannels(1); w.setsampwidth(2); w.setframerate(rate); w.writeframes(struct.pack(f"<{len(edited)}h", *edited))
            fades = workflow.crossfade(wav, src, segs, [{"source_s": [0.5, 0.75], "ms": 40}])
            ramps = workflow.declick(wav, segs, skip={r["output_sample"] for r in fades})
            with wave.open(str(wav)) as w:
                self.assertEqual(w.getnframes(), 60000)          # same length: the time map holds
                data = array.array("h", w.readframes(60000))
        self.assertEqual([(r["output_sample"], r["crossfade_samples"], r["crossfade_ms"]) for r in fades], [(24000, 1920, 40.0)])
        self.assertEqual([r["output_sample"] for r in ramps], [36000])  # the other splice is de-clicked as before
        self.assertEqual(data[23039], edited[23039])                    # untouched before the crossfade
        self.assertEqual(data[24960], edited[24960])                    # untouched after it
        # Inside it the outgoing sound runs on past the cut (source 24000.. = the removed word) under the incoming one.
        k = 960  # the middle: equal power, both sources at cos(pi/4)
        want = math.cos(math.pi / 4) * tone[24000 - 960 + k] + math.sin(math.pi / 4) * tone[36000 - 960 + k]
        self.assertLessEqual(abs(data[24000 - 960 + k] - want), 6)
        self.assertGreater(max(abs(x) for x in data[23040:24960]), 4000)  # no dip to silence: a crossfade, not a ramp

    def test_hard_cut_edges_are_chosen_by_listening(self):
        """wizard-os#1244: a hard cut on aligned word times clipped the next kept word ("Because") or left part of the
        tag. edge-search hears the window around nearby hard cuts (every cut applied) and keeps the edges that keep the
        neighbours and drop the removed words; the candidates are the asked edge and the quietest valleys near it."""
        import array, math, workflow
        rate = 16000
        mono = array.array("h", (int((0 if abs(i / rate - 1.0) < 0.01 else 9000) * math.sin(2 * math.pi * 220 * i / rate))
                                 for i in range(rate * 3)))
        cands = workflow.edge_candidates(mono, rate, 1.06, 0.5, 2.0)
        self.assertIn(1.06, cands)
        self.assertTrue(any(abs(c - 1.0) <= 0.01 for c in cands))       # the valley is a candidate
        self.assertTrue(all(1.06 - workflow.EDGE_REACH_S - 0.01 <= c <= 1.06 + workflow.EDGE_REACH_S + 0.01 for c in cands))
        self.assertLessEqual(len(cands), workflow.EDGE_CANDIDATES + 1)
        # the window with two cuts applied: 0.5-1.0 + 1.5-1.8 + 2.0-2.5 s
        snip = workflow.splice_snippet(mono, rate, 0.5, 2.5, [(1.0, 1.5, 40), (1.8, 2.0, 40)])
        self.assertEqual(len(snip), int(rate * 0.5) + int(rate * 0.3) + int(rate * 0.5))
        kept, removed = ["the", "victim,", "Because", "we're", "seeing"], ["right?", "it", "that"]
        near = {"victim", "because", "we're"}
        clean = workflow.edge_score("as the victim because we're seeing", kept, removed, near)
        lost = workflow.edge_score("as the victim, we're seeing", kept, removed, near)
        fused = workflow.edge_score("as the victim Raikkon we're seeing", kept, removed, near)
        heard = workflow.edge_score("the victim right because it that we're seeing", kept, removed, near)
        moved = workflow.edge_score("as the victim because we're seeing", kept, removed, near, moved=0.2)
        self.assertGreater(clean, lost)
        self.assertGreater(clean, fused)
        self.assertGreater(clean, heard)
        self.assertGreater(clean, moved)                                # same words heard: the asked edges win
        self.assertGreater(moved, lost)
        body = {"cuts": [{"start_s": 1.0, "end_s": 1.5, "lo_s": 0.5, "hi_s": 2.0, "ms": 40}], "fixed": [[2.2, 2.4]],
                "words": [["the", 0.5, 0.6], ["victim,", 0.6, 1.0]]}
        workflow._edge_cuts(body, 3.0)
        for bad in ({**body, "cuts": [{**body["cuts"][0], "lo_s": 1.2}]}, {**body, "fixed": [[2.4, 2.2]]},
                    {**body, "words": [["x", 2, 1]]}):
            with self.assertRaises(workflow.Rejected):
                workflow._edge_cuts(bad, 3.0)

    def test_clean_cuts_keeps_crossfade_ms_and_refuses_a_long_one(self):
        """wizard-os#1244: crossfade_ms rides on a cut (also when merged) and pcm-assemble validates the list."""
        import workflow
        py = "/opt/venv/bin/python" if Path("/opt/venv/bin/python").exists() else os.environ.get("E2E_MCP_PYTHON", sys.executable)
        code = """
import json, sys
sys.path.insert(0, sys.argv[1])
import mcp_server
cuts = mcp_server.clean_cuts([{"start_s": 1, "end_s": 2, "reason": "tag", "crossfade_ms": 40},
                              {"start_s": 1.5, "end_s": 2.5, "reason": "pause"},
                              {"start_s": 4, "end_s": 5, "reason": "pause", "crossfade_ms": 0}], 10)
try:
    mcp_server.clean_cuts([{"start_s": 1, "end_s": 2, "reason": "x", "crossfade_ms": 500}], 10)
    err = None
except mcp_server.ToolError as e:
    err = str(e)
print(json.dumps([cuts, err]))
"""
        env = {**os.environ, "VIDEO_DATA_DIR": tempfile.mkdtemp()}
        out = subprocess.run([py, "-I", "-c", code, str(Path(service.__file__).parent)], capture_output=True, text=True, env=env)
        if out.returncode and "No module named 'mcp'" in out.stderr:
            self.skipTest("MCP SDK not installed in this Python")
        self.assertEqual(out.returncode, 0, out.stderr[-2000:])
        cuts, err = json.loads(out.stdout.strip().splitlines()[-1])
        self.assertEqual([c.get("crossfade_ms") for c in cuts], [40.0, None])
        self.assertEqual(cuts[0]["end_s"], 2.5)
        self.assertIn("crossfade_ms", err)
        workflow._crossfades([{"source_s": [1.0, 2.5], "ms": 40}])
        for bad in ([{"source_s": [1.0], "ms": 40}], [{"source_s": [2, 1], "ms": 40}], [{"source_s": [1, 2], "ms": 90}],
                    [{"source_s": [1, 2], "ms": 40, "x": 1}]):
            with self.assertRaises(workflow.Rejected):
                workflow._crossfades(bad)

    def _rumble_wav(self, path, plan, rate=48000):
        """Like _speechy_wav, but the 'room' parts are loud low-frequency rumble (AC/handling noise, < 120 Hz) with
        a broadband level close to speech, and 'uh' is a short voiced filler the ASR did not transcribe."""
        import math, random, struct
        rnd = random.Random(11)
        out = bytearray()
        for kind, secs in plan:
            for i in range(int(secs * rate)):
                t = i / rate
                if kind == "tone":
                    env = 0.55 + 0.45 * math.sin(2 * math.pi * 4 * t)
                    v = env * sum(math.sin(2 * math.pi * 140 * k * t) / k for k in range(1, 12)) * 0.18
                elif kind == "uh":
                    v = sum(math.sin(2 * math.pi * 120 * k * t) / k for k in range(1, 12)) * 0.12
                else:  # room rumble: 50-110 Hz, ~-24 dBFS broadband, almost nothing in 300-3400 Hz
                    v = 0.05 * math.sin(2 * math.pi * 55 * t) + 0.03 * math.sin(2 * math.pi * 97 * t) + rnd.uniform(-1, 1) * 0.002
                v += 0.008 * math.sin(2 * math.pi * 55 * t)  # constant room tone under everything
                out += struct.pack("<h", max(-32767, min(32767, int(v * 32767))))
        with wave.open(str(path), "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(rate); w.writeframes(bytes(out))

    def test_room_rumble_pause_is_proposed_but_a_hidden_uh_is_not(self):
        """James' footage: a 3 s 'um ... [rumble]' gap stayed in the edit because broadband RMS called the rumble speech."""
        from editing import candidates_from
        with tempfile.TemporaryDirectory() as d:
            wav, out = Path(d) / "a.wav", Path(d) / "e.json"
            self._rumble_wav(wav, [("tone", 2), ("room", 3), ("tone", 2), ("room", 0.6), ("uh", 0.4), ("room", 0.6), ("tone", 2)])
            py = "/opt/venv/bin/python" if Path("/opt/venv/bin/python").exists() else sys.executable
            subprocess.run([py, "-I", str(Path(service.__file__).with_name("energy.py")), str(wav), str(out)], check=True, capture_output=True)
            env = json.loads(out.read_text())
        self.assertEqual(len(env["voice_dbfs"]), len(env["dbfs"]))
        words = [{"word": "first", "start": 0.1, "end": 1.95}, {"word": "second", "start": 5.05, "end": 6.95},
                 {"word": "third", "start": 8.65, "end": 10.5}]
        _, proposed, review, _ = candidates_from(words, 10.6, env)
        # The 3 s rumble-only gap (1.95-5.05) is cut down to handles.
        self.assertTrue(any(p["start_s"] <= 2.3 and p["end_s"] >= 4.7 for p in proposed), proposed)
        # The gap holding an untranscribed voiced 'uh' (7.6-8.0) is never proposed; it goes to owner review.
        self.assertFalse(any(p["start_s"] < 8.0 and p["end_s"] > 7.6 for p in proposed), proposed)
        self.assertTrue(any(r["start_s"] <= 7.6 and r["end_s"] >= 8.0 for r in review), review)

    def test_house_tightening_proposes_stutters_and_padding_but_not_grammatical_doubles(self):
        from editing import candidates_from
        def ws(text):
            out, t = [], 0.1
            for tok in text.split():
                out.append({"word": tok, "start": round(t, 2), "end": round(t + 0.3, 2)}); t += 0.35
            return out
        words = ws("So I I think, you know, the plan works. I know that that works, right, and we ship it.")
        cands, proposed, _, _ = candidates_from(words, words[-1]["end"] + 0.2)
        kinds = {(c["kind"], c["word"].strip(",").lower(), c.get("proposed")) for c in cands}
        self.assertIn(("repeat", "i", True), kinds)          # stutter: proposed
        self.assertIn(("repeat", "that", False), kinds)      # "that that": grammatical, review only
        self.assertIn(("discourse_marker", "you know", True), kinds)
        self.assertIn(("discourse_marker", "right", True), kinds)
        texts = lambda a, b: " ".join(w["word"] for w in words if w["start"] >= a - 1e-6 and w["end"] <= b + 1e-6)
        removed = " ".join(texts(p["start_s"], p["end_s"]) for p in proposed)
        self.assertIn("you know,", removed)
        self.assertNotIn("that that", removed)
        # Unpunctuated uses are content, never touched.
        plain = ws("I like it and you know what I mean")
        c2, p2, _, _ = candidates_from(plain, plain[-1]["end"] + 0.2)
        self.assertFalse([c for c in c2 if c["kind"] == "discourse_marker"], c2)

    def test_james_caption_style_caps_green_active_and_yellow_key_term(self):
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("Pillow not installed in this Python")
        root = Path(service.__file__).parent / "defleur"
        sys.path.insert(0, str(root / "skills/defleur-motion/scripts"))
        import caption_layer
        preset = json.loads((root / "defaults/james-preset.json").read_text())["caption"]
        font = subprocess.run(["fc-match", "-f", "%{file}", preset["font_match"]], capture_output=True, text=True).stdout.strip()
        if not font or not Path(font).is_file():
            self.skipTest("no fontconfig sans font")
        words = [{"word": w, "start": 0.2 + 0.4 * i, "end": 0.55 + 0.4 * i} for i, w in enumerate("the first level is money.".split())]
        with tempfile.TemporaryDirectory() as d:
            proj = Path(d)
            (proj / "locked-timeline.json").write_text(json.dumps({"words": words}))
            (proj / "caption-style.json").write_text(json.dumps({**preset, "font_path": font}))
            (proj / "visual-plan.json").write_text(json.dumps({"beats": [], "caption_emphasis": [1.2]}))  # inside "level" (1.0-1.35 s)
            self.assertEqual([len(c) for c in caption_layer.style_chunks(words, preset)], [3, 2])  # 'the first level' | 'is money.'
            draw = caption_layer.caption_engine(proj)
            frame = draw(Image.new("RGB", (1080, 1920), (40, 40, 40)), 0.35).convert("RGB")  # 'the' spoken
            px = list(frame.crop((120, 1220, 960, 1460)).getdata())
            green = sum(1 for r, g, b in px if g > 180 and r < 120 and b < 120)
            yellow = sum(1 for r, g, b in px if r > 200 and g > 180 and b < 90)
            self.assertGreater(green, 200)   # active word drawn green
            self.assertGreater(yellow, 200)  # key term drawn yellow
            silent = draw(Image.new("RGB", (1080, 1920), (40, 40, 40)), 0.57).convert("RGB")  # between words
            px2 = list(silent.crop((120, 1220, 960, 1460)).getdata())
            self.assertEqual(sum(1 for r, g, b in px2 if g > 180 and r < 120 and b < 120), 0)  # nothing green in a gap

    def test_caption_spellings_join_words_split_across_caption_chunks(self):
        """wizard-os#1021: "Pukwudgies" heard as PUG | WUDGIES (two caption chunks) and Novaire as NOVER become one right word."""
        from editing import Rejected, apply_caption_spellings, parse_caption_spellings, parse_vocabulary, vocabulary_prompt
        import workflow
        root = workflow.UPSTREAM_ROOT
        sys.path.insert(0, str(root / "skills/defleur-motion/scripts"))
        import caption_layer
        preset = json.loads((root / "defaults/james-preset.json").read_text())["caption"]
        heard = "why there are trolls carved in the old pug wudgies, said Mrs. Nover. pugwudgies again".split()
        words = [{"word": w, "start": round(0.3 * i, 3), "end": round(0.3 * i + 0.25, 3)} for i, w in enumerate(heard)]
        before = caption_layer.style_chunks(words, preset)
        split = next(i for i, w in enumerate(heard) if w == "pug")
        self.assertTrue(any(c[-1] == split for c in before), before)  # PUG ends a chunk, WUDGIES starts the next
        rules = parse_caption_spellings({"pug wudgies": "Pukwudgies", "novair|nover": "Novaire", "lenape": "Lenape"})
        fixed, report = apply_caption_spellings(words, rules)
        self.assertEqual([w["word"] for w in fixed],
                         "why there are trolls carved in the old Pukwudgies, said Mrs. Novaire. Pukwudgies again".split())
        self.assertEqual([r["heard"] for r in report["applied"]], ["pug wudgies,", "Nover.", "pugwudgies"])
        self.assertEqual(report["unmatched"], ["lenape"])
        puk = fixed[split]
        self.assertEqual((puk["start"], puk["end"]), (words[split]["start"], words[split + 1]["end"]))
        starts = [w["start"] for w in fixed]
        self.assertEqual(starts, sorted(starts))
        self.assertTrue(all(w["end"] > w["start"] for w in fixed))
        self.assertTrue(any(fixed[i]["word"] == "Pukwudgies," for c in caption_layer.style_chunks(fixed, preset) for i in c))
        # A replacement with more words than were heard spreads over the same span.
        more, _ = apply_caption_spellings([{"word": "second", "start": 1.0, "end": 1.2}, {"word": "renaissance", "start": 1.2, "end": 1.8}],
                                          parse_caption_spellings({"second renaissance": "The Second Renaissance"}))
        self.assertEqual([w["word"] for w in more], ["The", "Second", "Renaissance"])
        self.assertEqual((more[0]["start"], more[-1]["end"]), (1.0, 1.8))
        self.assertEqual(apply_caption_spellings(words, []), (words, {"applied": [], "unmatched": []}))
        for bad in ({}, [], {"x": ""}, {"": "X"}, {"a b c d e f g": "X"}, {"x": "a\nb"}, {"x": 3}, {"...": "X"}):
            with self.assertRaises(Rejected, msg=bad):
                parse_caption_spellings(bad)
        self.assertEqual(parse_vocabulary(["Novaire", " Pukwudgies", "Novaire"]), ["Novaire", "Pukwudgies"])
        self.assertEqual(vocabulary_prompt(["Novaire", "Lenape"]), "Names and terms: Novaire, Lenape.")
        for bad in ([], ["x" * 61], "Novaire", [""], ["a\tb"], ["name %d" % i for i in range(101)]):
            with self.assertRaises(Rejected, msg=bad):
                parse_vocabulary(bad)

    def test_clean_cuts_keeps_override_only_on_the_approved_range(self):
        # mcp_server needs the venv's MCP SDK; run it there (the unit suite itself runs on the system Python).
        py = "/opt/venv/bin/python" if Path("/opt/venv/bin/python").exists() else os.environ.get("E2E_MCP_PYTHON", sys.executable)
        code = """
import json, sys
sys.path.insert(0, sys.argv[1])
import mcp_server
a = mcp_server.clean_cuts([{"start_s": 1, "end_s": 2, "reason": "x", "owner_approved_sound": True},
                           {"start_s": 3, "end_s": 4, "reason": "y", "owner_approved_sound": "yes"}], 10)
b = mcp_server.clean_cuts([{"start_s": 1, "end_s": 2, "reason": "x", "owner_approved_sound": True},
                           {"start_s": 1.5, "end_s": 3, "reason": "y"}], 10)
print(json.dumps([a, b]))
"""
        env = {**os.environ, "VIDEO_DATA_DIR": tempfile.mkdtemp()}
        out = subprocess.run([py, "-I", "-c", code, str(Path(service.__file__).parent)], capture_output=True, text=True, env=env)
        if out.returncode and "No module named 'mcp'" in out.stderr:
            self.skipTest("MCP SDK not installed in this Python")
        self.assertEqual(out.returncode, 0, out.stderr[-2000:])
        rows, merged = json.loads(out.stdout.strip().splitlines()[-1])
        self.assertTrue(rows[0]["owner_approved_sound"])
        self.assertNotIn("owner_approved_sound", rows[1])
        self.assertNotIn("owner_approved_sound", merged[0])

    def test_fillers_reported_separately_from_lost_content(self):
        from editing import diff_words
        src = "so um this is the plan and uh we ship it".split()
        edit = "so this is the plan oh and we ship".split()
        lost, added, f_lost, f_added = diff_words(src, edit)
        self.assertEqual(lost, ["it"])
        self.assertEqual(added, [])
        self.assertEqual(sorted(f_lost), ["uh", "um"])
        self.assertEqual(f_added, ["oh"])

    def test_asr_spelling_variants_are_not_lost_words(self):
        from editing import diff_words, spelling_variant
        a = "peas climb happily up a simple string trellis today".split()
        b = "peas climb happily up a simple string trellies today".split()
        self.assertEqual(diff_words(a, b, variants=True), ([], [], [], [], [["trellis", "trellies"]]))
        self.assertTrue(spelling_variant("colour", "color"))
        # A real different word is still lost/added and is not a variant.
        c = "peas climb happily up a simple string ladder today".split()
        self.assertEqual(diff_words(a, c, variants=True), (["trellis"], ["ladder"], [], [], []))
        # Short words never count as variants (the/a, on/in).
        self.assertFalse(spelling_variant("on", "in"))
        self.assertEqual(diff_words("we sat on it".split(), "we sat in it".split())[:2], (["on"], ["in"]))
        # A dropped word next to a variant is still lost.
        d = "peas climb up a simple string trellies today".split()
        self.assertEqual(diff_words(a, d, variants=True)[0], ["happily"])

    def test_short_repetitive_transcript_loses_no_words_when_identical(self):
        from editing import diff_words
        loop = "hello this is a short test um of the video editor".split()
        a = loop * 4
        b = [w for w in a if w != "um"]  # ASR dropped every filler on the re-transcription
        self.assertEqual(diff_words(a, b), ([], [], ["um"] * 4, []))
        self.assertEqual(diff_words(a, b[:-2] + b[-1:])[:2], (["video"], []))

    def test_filler_cut_never_overlaps_adjacent_words(self):
        """Owner's real file: 'means' 38.12-38.38, 'um' 38.38-39.18, 'right' 39.18 (and 'be' .. 'um' 33.44-33.60 'friends')."""
        from editing import candidates_from
        words = [{"word": "be", "start": 31.8, "end": 32.08}, {"word": "um", "start": 33.44, "end": 33.6},
                 {"word": "friends", "start": 33.6, "end": 34.0}, {"word": "it", "start": 37.8, "end": 38.0},
                 {"word": "means", "start": 38.12, "end": 38.38}, {"word": "um", "start": 38.38, "end": 39.18},
                 {"word": "right", "start": 39.18, "end": 39.5}, {"word": "right", "start": 39.5, "end": 39.8},
                 {"word": "now", "start": 39.8, "end": 40.1}]
        cands, proposed, _, _ = candidates_from(words, 41.0)
        for c in cands:
            i = c["word_index"]
            lo, hi = c["cut"]
            if i:
                self.assertGreaterEqual(lo, words[i - 1]["end"], c)
            nxt = words[i + 1]["start"] if c["kind"] == "filler" else words[i + 1]["start"]
            self.assertLessEqual(hi, nxt, c)
            self.assertLess(lo, hi, c)
        for p in proposed:
            for k, w in enumerate(words):
                stutter = k + 1 < len(words) and w["word"] == words[k + 1]["word"]  # first of a repeat: house default cut
                if w["word"] != "um" and not stutter:
                    self.assertFalse(p["start_s"] < w["end"] and p["end_s"] > w["start"], (p, w))
        self.assertEqual([(p["start_s"], p["end_s"]) for p in proposed], [(33.42, 33.59), (38.39, 39.17), (39.19, 39.48)])

    def _kept(self, text, start=0.0, step=0.4):
        return [{"word": w, "start": round(start + i * step, 3), "end": round(start + i * step + 0.3, 3)} for i, w in enumerate(text.split())]

    def test_edit_asr_variance_far_from_cuts_does_not_fail_the_gate(self):
        from editing import cut_regions, edit_word_review
        sr = 48000
        words = self._kept("we decided to ship the plan um and it worked well for every single customer we had")
        um = words[6]  # 2.4-2.7 s; cut it out exactly
        blocks = [{"start_s": 0.0, "end_s": round(2.35 * sr) / sr}, {"start_s": round(2.75 * sr) / sr, "end_s": 7.0}]
        _, removed, kept = cut_regions(words, blocks, 7.0, timed=True)
        self.assertEqual(removed, ["um"])
        got = [w["word"] for w in kept if w["word"] != "customer"]  # ASR dropped 'customer' at 5.6 s, far from the cut
        rev = edit_word_review(kept, got, blocks, 7.0, words)
        self.assertEqual(rev["lost"], ["customer"])
        self.assertFalse(rev["fail"], rev)
        self.assertEqual([r["word"] for r in rev["asr_variance_far_from_cuts"]], ["customer"])
        self.assertEqual(rev["asr_variance_far_from_cuts"][0]["source_start_s"], 5.6)
        self.assertEqual(rev["lost_near_cuts"], [])

    def test_edit_real_lost_word_next_to_a_cut_fails_the_gate(self):
        from editing import cut_regions, edit_word_review
        sr = 48000
        words = self._kept("we decided to ship the plan um and it worked well for every single customer we had")
        blocks = [{"start_s": 0.0, "end_s": round(2.35 * sr) / sr}, {"start_s": round(2.75 * sr) / sr, "end_s": 7.0}]
        _, _, kept = cut_regions(words, blocks, 7.0, timed=True)
        got = [w["word"] for w in kept if w["word"] != "and"]  # 'and' 2.8-3.1 s starts 0.05 s after the cut edge
        rev = edit_word_review(kept, got, blocks, 7.0, words)
        self.assertTrue(rev["fail"], rev)
        self.assertEqual([r["word"] for r in rev["lost_near_cuts"]], ["and"])
        self.assertEqual(rev["asr_variance_far_from_cuts"], [])

    def test_collapsed_alignment_words_are_kept_and_bounded_by_neighbours(self):
        """Owner's file: words 81-96 all aligned to 22.98-22.98. They are in the source, so they belong in the expected
        list; a lost one is ASR variance only when its timed neighbours bound it far from every cut."""
        from editing import cut_regions, edit_word_review
        words = self._kept("so here is the thing about") + [
            {"word": w, "start": 3.0, "end": 3.0} for w in "i mean somebody who cares".split()] + self._kept(
            "about you is more valuable than this", start=4.0)
        blocks = [{"start_s": 0.0, "end_s": 6.0}, {"start_s": 6.5, "end_s": 8.0}]
        _, _, kept = cut_regions(words, blocks, 8.0, timed=True)
        self.assertIn("somebody", [w["word"] for w in kept])
        got = [w["word"] for w in kept if w["word"] != "somebody"]
        rev = edit_word_review(kept, got, blocks, 8.0, words)
        self.assertFalse(rev["fail"], rev)
        self.assertEqual(rev["asr_variance_far_from_cuts"][0]["timing"], "collapsed alignment; bounded by neighbours")
        # Same collapsed word, but now a cut sits inside its neighbour-bounded span -> not provable -> fails.
        blocks2 = [{"start_s": 0.0, "end_s": 3.2}, {"start_s": 3.6, "end_s": 8.0}]
        _, _, kept2 = cut_regions(words, blocks2, 8.0, timed=True)
        rev2 = edit_word_review(kept2, [w["word"] for w in kept2 if w["word"] != "somebody"], blocks2, 8.0, words)
        self.assertTrue(rev2["fail"], rev2)

    def test_delivery_asr_variance_passes_but_many_or_clustered_losses_fail(self):
        from editing import delivery_word_review
        edited = self._kept(" ".join(f"word{i}" for i in range(100)))
        names = [w["word"] for w in edited]
        ok = delivery_word_review(edited, [n for n in names if n not in ("word10", "word50", "word90")])
        self.assertFalse(ok["fail"], ok)
        self.assertEqual(len(ok["asr_variance"]), 3)
        many = delivery_word_review(edited, [n for i, n in enumerate(names) if i % 15])
        self.assertTrue(many["fail"], many)
        cluster = delivery_word_review(edited, [n for i, n in enumerate(names) if not 40 <= i < 44])
        self.assertTrue(cluster["fail"], cluster)
        self.assertIn("cluster", cluster["reason"])

    def test_edit_plan_tolerates_audio_slightly_longer_than_video(self):
        """start_edit's duration is the audio (121.728 s); the project's video is 121.726 s."""
        plan = {"segments": [{"start_s": 0.0, "end_s": 33.42, "reason": "kept"}, {"start_s": 33.59, "end_s": 121.728, "reason": "kept"}]}
        out = service.edit_plan(plan, 121.726)
        self.assertEqual(out["segments"][-1]["end_s"], 121.726)
        self.assertEqual(plan["segments"][-1]["end_s"], 121.728)  # the caller's object is not mutated
        with self.assertRaises(service.Rejected):
            service.edit_plan({"segments": [{"start_s": 0.0, "end_s": 121.9, "reason": "kept"}]}, 121.726)
        import workflow
        rows = workflow._segments([{"start_s": 0.0, "end_s": 10.03, "reason": "kept"}], 10.0)
        self.assertEqual(rows[-1]["end_s"], 10.0)
        with self.assertRaises(service.Rejected):
            workflow._segments([{"start_s": 0.0, "end_s": 10.2, "reason": "kept"}], 10.0)

    def test_empty_cut_list_keeps_the_whole_source(self):
        py = "/opt/venv/bin/python" if Path("/opt/venv/bin/python").exists() else os.environ.get("E2E_MCP_PYTHON", sys.executable)
        code = """
import json, sys
sys.path.insert(0, sys.argv[1])
import mcp_server
cuts = mcp_server.clean_cuts([], 121.728)
print(json.dumps([cuts, mcp_server.keeps_from(cuts, 121.728), mcp_server.preview_keeps(mcp_server.keeps_from(cuts, 121.728)),
                  "empty" in json.dumps(mcp_server.GUIDE)]))
"""
        env = {**os.environ, "VIDEO_DATA_DIR": tempfile.mkdtemp()}
        out = subprocess.run([py, "-I", "-c", code, str(Path(service.__file__).parent)], capture_output=True, text=True, env=env)
        if out.returncode and "No module named 'mcp'" in out.stderr:
            self.skipTest("MCP SDK not installed in this Python")
        self.assertEqual(out.returncode, 0, out.stderr[-2000:])
        cuts, keeps, preview, guide = json.loads(out.stdout.strip().splitlines()[-1])
        self.assertEqual(cuts, [])
        self.assertEqual(keeps, [{"start_s": 0.0, "end_s": 121.728, "reason": "kept speech"}])
        self.assertEqual(preview, [{"start_s": 0.0, "end_s": 60.0, "reason": "kept speech"}])
        self.assertTrue(guide)

    def test_near_cut_word_cleared_only_when_local_recheck_hears_it_in_place(self):
        """Owner's file: full edited ASR merged 'means [cut] right a friend' into 'means a friend'; a focused pass on the
        same edited audio heard 'that mean right friend of a friend'."""
        from editing import cut_regions, edit_word_review, recheck_result, recheck_windows
        sr = 48000
        words = self._kept("so that means um right a friend of a friend so somebody who")
        um = words[3]
        blocks = [{"start_s": 0.0, "end_s": round((um["start"] + 0.01) * sr) / sr},
                  {"start_s": round((um["end"] - 0.01) * sr) / sr, "end_s": 6.0}]
        _, _, kept = cut_regions(words, blocks, 6.0, timed=True)
        got = [w["word"] for w in kept if w["word"] != "right"]
        rev = edit_word_review(kept, got, blocks, 6.0, words)
        self.assertEqual([r["word"] for r in rev["lost_near_cuts"]], ["right"])
        wins = recheck_windows(rev["lost_near_cuts"], blocks, 5.6)
        self.assertEqual(len(wins), 1)
        heard = recheck_result(wins[0], kept, blocks, "that mean right friend of a friend so".split(), rev["lost_near_cuts"])
        self.assertEqual(heard, [rev["lost_near_cuts"][0]["source_index"]])
        # 'right' heard only somewhere else (not at its position) does not clear it.
        self.assertEqual(recheck_result(wins[0], kept, blocks, "so that means a friend of a friend right".split(),
                                        rev["lost_near_cuts"]), [])
        # And not heard at all -> still lost.
        self.assertEqual(recheck_result(wins[0], kept, blocks, "so that means a friend of a friend".split(), rev["lost_near_cuts"]), [])

    def test_portrait_preview_scales_before_segment_trims(self):
        """Owner's file: the 2-segment preview of a 1080x1920 60 fps source trimmed full-size frames and scaled after
        concat; ffmpeg peaked at 5.1 GB RSS and failed (ENOMEM) under the 1 GiB native limit. Scaling once before the
        trims measured 85 MB on the same file. The graph must scale before any trim, and the preview must still render."""
        seen = []
        real = service.native
        def spy(args, *a, **kw):
            if "-filter_complex" in args:
                seen.append(args[args.index("-filter_complex") + 1])
            return real(args, *a, **kw)
        portrait = self.root / "portrait-cuts.mp4"
        subprocess.run(["/usr/bin/ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=1080x1920:rate=60",
                        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-t", "4", "-c:v", "libx264", "-preset", "ultrafast",
                        "-threads", "2", "-pix_fmt", "yuv420p", "-c:a", "aac", "-ac", "2", str(portrait)], check=True, timeout=120)
        plan = {"segments": [{"start_s": 0.0, "end_s": 2.5, "reason": "kept"}, {"start_s": 2.8, "end_s": 4.03, "reason": "kept"}]}
        plan = service.edit_plan(plan, 4.0)
        with patch.object(service, "native", spy):
            service.render(portrait, self.root / "portrait-cuts-preview.mp4", plan)
        graph = seen[0]
        self.assertLess(graph.index("scale=270:480"), graph.index("trim="), graph)
        self.assertEqual(graph.count("scale="), 1, graph)
        self.assertTrue((self.root / "portrait-cuts-preview.mp4").stat().st_size > 0)

    def test_capabilities_report_browser_and_resources(self):
        os.environ["BROWSER_URL"] = "http://127.0.0.1:9"
        try:
            status, caps = self.request("GET", "/v1/capabilities")
        finally:
            del os.environ["BROWSER_URL"]
        self.assertEqual(status, 200)
        self.assertEqual(caps["version"], "0.13.2")
        b = caps["workflow"]["motion"]["browser"]
        self.assertFalse(b["reachable"])
        self.assertIn("Browser app", b["fix"])
        self.assertTrue(caps["workflow"]["motion"]["gsap_present"])
        res = caps["workflow"]["resources"]
        self.assertGreater(res["host_ram_bytes"], 0)
        self.assertGreater(res["data_disk_free_bytes"], 0)
        self.assertIn("per_job_estimates", res)
        self.assertGreaterEqual(caps["limits"]["duration_s"], 900)
        self.assertGreaterEqual(caps["limits"]["output_duration_s"], 300)

    def _mcp_py(self, code, *args):
        """Run code against mcp_server in the venv Python (the MCP SDK is not in the service Python); returns its last JSON line."""
        py = "/opt/venv/bin/python" if Path("/opt/venv/bin/python").exists() else os.environ.get("E2E_MCP_PYTHON", sys.executable)
        env = {**os.environ, "VIDEO_DATA_DIR": tempfile.mkdtemp()}
        out = subprocess.run([py, "-I", "-c", "import sys, json\nsys.path.insert(0, sys.argv[1])\nimport mcp_server\n" + code,
                              str(Path(service.__file__).parent), *args], capture_output=True, text=True, env=env)
        if out.returncode and "No module named 'mcp'" in out.stderr:
            self.skipTest("MCP SDK not installed in this Python")
        self.assertEqual(out.returncode, 0, out.stderr[-2000:])
        return json.loads(out.stdout.strip().splitlines()[-1])

    def test_agent_check_match_mismatch_unknown(self):
        r = self._mcp_py("""
c = mcp_server.agent_check
hermes = {"name": "mcp", "version": "0.1.0"}
print(json.dumps({
  "match": c("Hermes Agent", "claude-opus-5-5", hermes),
  "match_1m": c("hermes-agent", "anthropic/Claude-Opus-5-5[1m]", None),
  "mismatch_model": c("Hermes Agent", "gpt-5", hermes),
  "mismatch_client": c("Hermes Agent", "claude-opus-5-5", {"name": "claude-code", "version": "2.1"}),
  "unknown_model": c("Hermes Agent", None, hermes),
  "unknown_all": c(None, None, None),
  "older_opus": mcp_server.model_matches("claude-opus-4-1"),
  "spellings": [mcp_server.model_matches(m) for m in ("Claude Opus 5.5", "us.vendor.claude-opus-5-5-v1:0", "claude-opus-5-5-20260601",
                                                      "claude-opus-5-50", "claude-sonnet-5-5", "gpt-5")],
  "intended": mcp_server.INTENDED}))
""")
        self.assertIs(r["match"]["match"], True)
        self.assertFalse(r["match"]["requires_owner_confirmation"])
        self.assertIsNone(r["match"]["warning"])
        self.assertIs(r["match_1m"]["match"], True)
        for k in ("mismatch_model", "mismatch_client"):
            self.assertIs(r[k]["match"], False, k)
            self.assertTrue(r[k]["requires_owner_confirmation"])
            self.assertIn("Hermes Agent with Claude Opus 5.5", r[k]["warning"])
            self.assertIn("Continue?", r[k]["warning"])
        self.assertIn("gpt-5", r["mismatch_model"]["warning"])
        self.assertEqual(r["mismatch_client"]["detected_client"]["harness"], "Claude Code")
        for k in ("unknown_model", "unknown_all"):
            self.assertEqual(r[k]["match"], "unknown", k)
            self.assertTrue(r[k]["requires_owner_confirmation"])
        self.assertIn("only what the agent reports", r["unknown_model"]["model_note"])
        self.assertFalse(r["older_opus"])
        self.assertEqual(r["spellings"], [True, True, True, False, False, False])
        self.assertEqual(r["intended"], {"harness": "Hermes Agent", "model": "Claude Opus 5.5", "model_id": "claude-opus-5-5"})

    def test_guide_defaults_to_motion_with_one_combined_approval(self):
        g = self._mcp_py("print(json.dumps({'guide': mcp_server.GUIDE, 'instructions': mcp_server.mcp.instructions}))")
        steps, text = g["guide"]["steps"], json.dumps(g["guide"])
        self.assertTrue(steps[0].startswith("0. Agent check"))
        self.assertIn("ON by default", g["guide"]["default_edit"])
        self.assertTrue(any("ONE approval question" in x and "motion plan" in x for x in steps))
        self.assertTrue(any("render_final(project_id, {'motion': true})" in x for x in steps))
        self.assertNotIn("Skip this for a plain captioned", text)
        self.assertIn("SKILL.md", g["guide"]["skill"])
        for w in ("agent_harness", "ONE owner approval", "render_final({'motion': true})", "SKILL.md"):
            self.assertIn(w, g["instructions"])
        # ordering: approval (5) before apply_cuts (6) before submit_motion (7) before render (9)
        idx = lambda needle: next(i for i, x in enumerate(steps) if needle in x)
        self.assertLess(idx("ONE approval question"), idx("6. apply_cuts"))
        self.assertLess(idx("6. apply_cuts"), idx("submit_motion ->"))
        self.assertLess(idx("submit_motion ->"), idx("9. render_final"))

    def test_render_status_elapsed_is_live_with_sub_stage(self):
        r = self._mcp_py("""
run = {"id": "run-" + "a" * 32, "kind": "render_final", "project": "b" * 32, "state": "running", "step": "final-render",
       "steps": [{"stage": "face-crop", "elapsed_s": 41.0}], "created": 1000.0, "updated": 1048.9, "stage_started": 1045.0,
       "progress": {"phase": "motion-capture", "phase_elapsed_s": 3.0, "elapsed_s": 3.9, "frames_total": 7200,
                    "frames_captured": 120, "phases_done": [{"phase": "prepare", "seconds": 0.9}], "estimate_remaining_s": 1900}}
a, b = mcp_server.public_run(run, now=1100.0), mcp_server.public_run(run, now=1700.0)
done = mcp_server.public_run({**run, "state": "done", "result": {}}, now=5000.0)
print(json.dumps([a, b, done]))
""")
        a, b, done = r
        self.assertEqual(a["elapsed_s"], 100.0)        # not frozen at the last save (48.9)
        self.assertEqual(b["elapsed_s"], 700.0)
        self.assertEqual(a["step_elapsed_s"], 55.0)
        self.assertEqual(a["sub_stage"]["phase"], "motion-capture")
        self.assertEqual(a["sub_stage"]["frames_captured"], 120)
        self.assertGreater(b["sub_stage"]["phase_elapsed_s"], a["sub_stage"]["phase_elapsed_s"])
        self.assertGreater(a["estimate_remaining_s"], b["estimate_remaining_s"])
        self.assertEqual(a["stages_left"], ["asr", "acoustic-scan", "delivery-gate", "save-to-files"])
        self.assertIn("final-render / motion-capture", a["next"])
        self.assertEqual(done["elapsed_s"], 48.9)       # finished runs keep their real duration

    def test_job_progress_file_is_live_and_cleared(self):
        import workflow
        folder = self.root / "progress-test"
        folder.mkdir()
        jid = "c" * 32
        ctx = workflow.Ctx(folder / (jid + ".stage"), None, None, None)
        ctx.progress("prepare", frames_total=600, estimate_s=200)
        time.sleep(0.05)
        ctx.progress("motion-capture")
        (folder / (jid + ".work") / "picture-frames").mkdir(parents=True)
        for i in range(3):
            (folder / (jid + ".work") / "picture-frames" / f"{i:06d}.jpg").write_bytes(b"x")
        p = service.job_progress(folder, jid)
        self.assertEqual(p["phase"], "motion-capture")
        self.assertEqual([x["phase"] for x in p["phases_done"]], ["prepare"])
        self.assertEqual((p["frames_total"], p["frames_captured"], p["estimate_total_s"]), (600, 3, 200))
        self.assertLessEqual(p["estimate_remaining_s"], 200)
        self.assertIsNone(service.job_progress(folder, "d" * 32))
        # adaptive: with a measured capture rate the estimate follows it; once overdue it says so instead of showing 0
        prog = json.loads((folder / (jid + ".progress")).read_text())
        prog.update({"started": time.time() - 100, "phase_started": time.time() - 90})
        (folder / (jid + ".progress")).write_text(json.dumps(prog))
        for i in range(3, 60):
            (folder / (jid + ".work") / "picture-frames" / f"{i:06d}.jpg").write_bytes(b"x")
        p = service.job_progress(folder, jid)
        self.assertAlmostEqual(p["estimate_remaining_s"], (600 - 60) * 1.5 + 600 * 0.07, delta=3)
        prog.update({"phase": "captions-encode", "started": time.time() - 5000})
        (folder / (jid + ".progress")).write_text(json.dumps(prog))
        self.assertGreater(service.job_progress(folder, jid)["estimate_remaining_s"], 0)
        prog.update({"phase": "motion-capture"})
        (folder / (jid + ".progress")).write_text(json.dumps(prog))
        shutil.rmtree(folder / (jid + ".work"))
        p = service.job_progress(folder, jid)
        self.assertNotIn("estimate_remaining_s", p)
        self.assertIn("longer than the rough estimate", p["estimate_note"])
        for name in ("_final_render", "_motion_capture", "_face_crop"):  # every render sub-stage reports progress
            import inspect
            self.assertIn("ctx.progress(", inspect.getsource(getattr(workflow, name)), name)
        src = inspect.getsource(workflow._final_render)
        for phase in ("prepare", "motion-capture", "live-frames-crop", "captions-encode", "encode-verify", "decode-check"):
            self.assertIn(f'ctx.progress("{phase}"', src)

    def test_framing_flag_says_how_far_into_the_caption_band(self):
        """Owner's 4K60 portrait file: crop = full frame (portrait source), chin ~0-90 px under the caption top. The flag must
        say that (count, px, which region) instead of a vague 'faces near safety margin or caption band'."""
        import inspect
        import face_audit
        src = inspect.getsource(face_audit.main)
        self.assertNotIn("outside the crop margin or inside the caption band", src)
        for must in ("reach into the caption band", "px below the caption top", "chin/neck", "no fixed crop of this setup can avoid it",
                     "caption_band_overlap_px", "near_crop_edge"):
            self.assertIn(must, src)
        # portrait 1080x1920 source, a head that moves between y 560 and y 1420 (as in the owner's file): no fixed crop keeps
        # every sampled face above the captions, so it is flagged rather than silently moved
        boxes = [[277.0, 560.0, 520.0, 545.0], [167.0, 875.0, 560.0, 545.0]]
        crop, zoom, feasible = face_audit.plan_crop(boxes, 1080, 1920, 1080 / 1920, 1240 / 1920)
        self.assertFalse(feasible)
        box = [277.0, 700.0, 520.0, 545.0]  # bottom at 1245 px, caption top 1240 px
        inside, clear = face_audit.judge(box, [0, 0, 1080, 1920], 1240 / 1920)
        self.assertTrue(inside)
        self.assertFalse(clear)

    def test_a_face_leaning_a_few_px_into_the_caption_band_does_not_fail_its_setup(self):
        """wizard-os#1343: trickster #3's x 1401 setup failed at zoom 0.92 because 1 of 72 face boxes (+ its own 15% margin)
        reached 6 px into the caption band: the crop was planned with the median face's margin, the check used each
        face's own. Clips then refused the Short as 'no face'."""
        import face_audit
        cap = 1220 / 1920
        calm, lean = [1250.0, 238.0, 295.0, 415.0], [1245.0, 197.0, 305.0, 456.0]   # he leans in once: a taller box
        boxes = [calm] * 71 + [lean]
        old = face_audit._plan_crop(boxes, 1920, 1080, 1080 / 1920, cap, False)
        self.assertTrue(old[2])
        self.assertEqual(face_audit.judge(lean, old[0], cap), (True, False))   # what 0.13.1 did: the plan's crop fails it
        crop, zoom, ok = face_audit.plan_crop(boxes, 1920, 1080, 1080 / 1920, cap)
        self.assertTrue(ok)
        depths = face_audit.band_depths(boxes, crop, cap)
        self.assertTrue(all(face_audit.judge(b, crop, cap)[0] for b in boxes))
        self.assertTrue(face_audit.band_slack_ok(depths, len(boxes)))
        self.assertLessEqual(max(depths), face_audit.BAND_SLACK_PX)
        # a setup that already cleared the band keeps exactly the crop it had
        fine = [[1250.0, 200.0, 295.0, 415.0]] * 20
        self.assertEqual(face_audit.plan_crop(fine, 1920, 1080, 1080 / 1920, cap),
                         face_audit._plan_crop(fine, 1920, 1080, 1080 / 1920, cap, False))
        # a face that sits low in every sample still fails: a few px in a handful of samples, never most of them
        low = [[1250.0, 300.0, 295.0, 415.0]] * 40
        self.assertFalse(face_audit.plan_crop(low, 1920, 1080, 1080 / 1920, cap)[2])
        self.assertFalse(face_audit.band_slack_ok([5.0] * 8, 72))
        self.assertFalse(face_audit.band_slack_ok([30.0], 72))
        self.assertTrue(face_audit.band_slack_ok([6.0], 72))
        src = Path(face_audit.__file__).read_text()
        self.assertIn("passed = bool(detected) and not edge and (not band or slack) and feasible", src)
        self.assertIn('band_y = int((y + h * cap_frac) * s_)', src)   # into_caption_band is the count, not a pixel line
        mcp = Path(face_audit.__file__).with_name("mcp_server.py").read_text()
        self.assertIn('"into_caption_band": int(s.get("into_caption_band") or 0)', mcp)

    def test_motion_check_passes_plans_without_caption_suppression(self):
        """Owner's real-file motion run: six beats, captions shown throughout (no caption_suppress) -> the delivery gate failed
        'captions_suppressed_where_declared' although nothing was declared."""
        from motion_frames import suppression_ok
        self.assertTrue(suppression_ok([], []))
        rng = [{"start": 1.0, "end": 2.0, "reason": "graphic says it"}]
        self.assertFalse(suppression_ok(rng, []))                       # declared but never sampled
        self.assertTrue(suppression_ok(rng, [{"cue_on": False, "caption_band_changed_fraction": 0.001}]))
        self.assertFalse(suppression_ok(rng, [{"cue_on": True, "caption_band_changed_fraction": 0.001}]))
        self.assertFalse(suppression_ok(rng, [{"cue_on": False, "caption_band_changed_fraction": 0.02}]))

    def test_house_preset_keeps_captions_on_for_the_whole_video(self):
        """Split test 2026-10-10: an author suppressed captions on every beat (~19 of 27 s) and James flagged it. The house
        preset sets caption.always_on, and a plan that switches captions off anywhere is refused before capture."""
        import motion
        import workflow
        preset = json.loads((workflow.UPSTREAM_ROOT / workflow.DEFAULTS[0]).read_text())["caption"]
        self.assertIs(preset["always_on"], True)
        beat = {"start": 1.0, "end": 3.0, "caption_treatment": "show"}
        self.assertEqual(motion.caption_policy_violations({"beats": [beat]}, preset), [])
        bad = motion.caption_policy_violations({"beats": [{**beat, "caption_treatment": "suppress"}],
                                                "caption_suppress": [{"start": 1.5, "end": 2.5, "reason": "graphic says it"}]}, preset)
        self.assertEqual(len(bad), 2)
        self.assertTrue(any("caption_suppress 0" in v for v in bad) and any("beat 0" in v for v in bad))
        # An owner/project preset may opt out explicitly.
        self.assertEqual(motion.caption_policy_violations({"beats": [{**beat, "caption_treatment": "suppress"}],
                                                          "caption_suppress": [{"start": 1.5, "end": 2.5, "reason": "r"}]},
                                                         {**preset, "always_on": False}), [])
        # The capture stage enforces it: the check runs on the resolved caption style before any frame is captured.
        self.assertIn("motion.caption_policy_violations(plan, style)", Path(workflow.__file__).read_text())

    def test_skill_md_served_and_agent_skills_format(self):
        c = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        c.request("GET", "/SKILL.md")
        r = c.getresponse()
        body = r.read().decode()
        c.close()
        self.assertEqual(r.status, 200)
        self.assertTrue(r.getheader("Content-Type").startswith("text/markdown"))
        self.assertEqual(r.getheader("X-Content-SHA256"), hashlib.sha256(body.encode()).hexdigest())
        self.assertTrue(body.startswith("---\nname: defleur-video-editing\ndescription: "))
        for must in ("Agent check", "requires_owner_confirmation", "One approval question", "words_lost_near_cuts",
                     "asr_variance_far_from_cuts", "several frames", "beats_delivered", "{'motion': true}", "Hermes Agent with Claude Opus 5.5"):
            self.assertIn(must, body)

    def test_proxy_remembers_mcp_client_info(self):
        init = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "hermes-agent", "version": "1.2<script>"}}}).encode()
        got = json.loads(service.mcp_client_seen("10.0.0.9", init, "python-httpx/0.28"))
        self.assertEqual((got["name"], got["version"], got["user_agent"]), ("hermes-agent", "1.2script", "python-httpx/0.28"))
        self.assertEqual(json.loads(service.mcp_client_seen("10.0.0.9", b'{"method":"tools/call"}', None))["name"], "hermes-agent")
        self.assertIsNone(service.mcp_client_seen("10.0.0.10", b'{"method":"tools/call"}', None))

    # ---------- style packs (wizard-os#1012) ----------

    def style_pack(self, **over):
        """A window-layout pack with every feature (slots, layers, insert box, joins, finish) on installed fonts."""
        spec = {"schema": "defleur-video-style/1", "id": "test-window", "name": "Test window", "author": "builder test", "version": 1,
                "layout": {"mode": "window", "rect": [0, 660, 1080, 608], "background": "#000000", "grade": {"contrast": 1.04, "saturation": 1.05}},
                "preset": {"caption": {"font": "Montserrat:style=Bold", "font_size_px": 68, "uppercase": True, "max_words": 3,
                                       "text_color": "#FFFFFF", "active_color": "#B59662", "outline_color": "#000000", "outline_width_px": 5,
                                       "shadow_px": 0, "active_scale": 1.0, "safe_rect": [40, 1360, 1040, 1560], "anchor": "top",
                                       "pop_from_scale": 0.85, "pop_ms": 80}},
                "slots": {"title": {"max_chars": 32}, "tagline": {"max_chars": 40}},
                "text_layers": [{"id": "title", "kind": "slot", "font": "Montserrat:style=Bold", "size_px": 96, "color": "#FFFFFF", "top_px": 330, "max_lines": 2},
                                {"id": "tagline", "kind": "slot", "font": "Playfair Display:style=Italic", "size_px": 80, "color": "#B59662",
                                 "top_by_lines": {"of": "title", "1": 470, "2": 560}},
                                {"id": "wordmark", "kind": "fixed", "size_px": 50, "letter_spacing_px": 7, "bottom_margin_px": 120,
                                 "runs": [{"text": "THE SECOND ", "font": "Cormorant Garamond", "color": "#F2EEE6"},
                                          {"text": "RENAISSANCE", "font": "Cormorant Garamond:style=Italic", "color": "#B59662"}]}],
                "inserts": {"box": [0, 650, 1080, 680], "fade_in_s": 0.3, "fade_out_s": 0.3,
                            "pacing": {"min_s": 0.5, "max_s": 1.0, "first_by_s": 1.0, "min_gap_s": 0.2, "share_min": 0.1, "share_max": 0.8}},
                "joins": {"punch_in": 1.08}, "finish": {"fade_in_s": 0.3, "fade_out_s": 0.4, "loudness_lufs": -14, "true_peak_db": -1.5},
                "agent_rules": {"captions": "Window captions in y 1360-1560.", "approval": "Show title and tagline with 2 alternates each."},
                "references": [{"title": "Reference Short", "url": "https://example.com/ref"}]}
        spec.update(over)
        return {"files": {"style.json": json.dumps(spec), "STYLE.md": "# Test window\nEdit by these rules.\n"}}

    def loop_edges(self, final: Path) -> dict:
        """wizard-os#1168 measures of a Short's two ends, from the decoded final: frame-mean brightness of the last 0.5 s
        against the 2 s before it (or all of it, when shorter), the first frame against the first 0.5 s, and the audio
        level of each 0.1 s of the last 0.5 s against the 2 s before it."""
        import array, math
        gray = subprocess.run(["ffmpeg", "-v", "error", "-i", str(final), "-f", "rawvideo", "-pix_fmt", "gray", "-"],
                              capture_output=True, check=True).stdout
        n = 1080 * 1920
        means = [sum(gray[i * n:(i + 1) * n:97]) / len(gray[i * n:(i + 1) * n:97]) for i in range(len(gray) // n)]
        rate = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=r_frame_rate", "-of", "csv=p=0",
                               str(final)], capture_output=True, text=True, check=True).stdout.strip().split("/")
        half = round(0.5 * int(rate[0]) / int(rate[1] if len(rate) > 1 else 1))
        last, before = means[-half:], means[max(0, len(means) - 5 * half):-half]
        pcm = array.array("h", subprocess.run(["ffmpeg", "-v", "error", "-i", str(final), "-f", "s16le", "-ac", "1", "-ar", "48000", "-"],
                                              capture_output=True, check=True).stdout)
        rms = lambda xs: math.sqrt(sum(x * x for x in xs) / max(1, len(xs)))
        win = 4800
        return {"last_vs_before": (sum(last) / len(last)) / (sum(before) / len(before)),
                "last_frame_vs_before": means[-1] / (sum(before) / len(before)),
                "first_frame_vs_first_half_s": means[0] / (sum(means[:half]) / half),
                "audio_tail": [rms(pcm[len(pcm) - (k + 1) * win:len(pcm) - k * win]) for k in reversed(range(5))],
                "audio_before": rms(pcm[max(0, len(pcm) - 25 * win):len(pcm) - 5 * win])}

    def assert_loops_without_fades(self, final: Path, audio=True):
        """The issue's done-when: last 0.5 s at the brightness of the 2 s before (within 10%), no black first or last frame,
        no audio fade over the final 0.5 s (each 0.1 s within 10% of the level before; the last one carries the 5 ms
        de-click and the AAC encoder's end, so within 20%)."""
        m = self.loop_edges(final)
        self.assertGreater(m["last_vs_before"], 0.9, m)
        self.assertLess(m["last_vs_before"], 1.1, m)
        self.assertGreater(m["last_frame_vs_before"], 0.9, m)
        self.assertGreater(m["first_frame_vs_first_half_s"], 0.9, m)
        if audio:
            for level in m["audio_tail"][:-1]:
                self.assertGreater(level, 0.9 * m["audio_before"], m)
            self.assertGreater(m["audio_tail"][-1], 0.8 * m["audio_before"], m)
        return m

    def test_style_pack_validation_refuses_with_plain_reasons(self):
        import styles
        resolved, files, digest = styles.check_pack(self.style_pack())
        self.assertEqual(resolved["layout"]["mode"], "window")
        self.assertTrue(resolved["text_layers"][1]["font_path"].endswith("PlayfairDisplay-Italic.ttf"))
        self.assertTrue(resolved["text_layers"][2]["runs"][1]["font_path"].endswith("CormorantGaramond-Italic.ttf"))
        self.assertRegex(digest, "^[a-f0-9]{64}$")
        bad = [({"colour": "#FFFFFF"}, "unknown key 'colour'"),
               ({"preset": {"caption": {"font": "Comic Neue:style=Bold", "safe_rect": [40, 1360, 1040, 1560]}}}, "isn't installed"),
               ({"inserts": {"box": [0, 650, 1080, 680], "ken_burns": True}}, "can't draw Ken Burns"),
               ({"layout": {"mode": "split"}}, "can draw only 'crop'"),
               ({"layout": {"mode": "crop"}}, "crop layout's caption renderer can't draw that yet"),
               ({"id": "defleur-house"}, "built in"), ({"version": "1.2"}, "whole number")]
        for over, reason in bad:
            with self.subTest(over=over):
                with self.assertRaisesRegex(styles.StyleError, re.escape(reason) if "'" not in reason else reason):
                    styles.check_pack(self.style_pack(**over))
        pack = self.style_pack()
        for name, value, reason in (("render.py", "print(1)", "data only"), ("STYLE.md", "#!/bin/sh\nrm -rf /", "data only"),
                                    ("notes.txt", "hi", "not allowed in a pack"), ("references/a.png", {"base64": "aGVsbG8="}, "real .png")):
            with self.subTest(file=name):
                with self.assertRaisesRegex(styles.StyleError, reason):
                    styles.check_pack({"files": {**pack["files"], name: value}})

    def test_style_registry_house_default_test_gate_and_retire(self):
        import styles
        with tempfile.TemporaryDirectory(dir=self.root) as temp, patch.object(styles, "ROOT", Path(temp)):
            self.assertIsNone(styles.resolve(None))                   # no style: the house path, nothing changes
            self.assertIsNone(styles.resolve("defleur-house", "1"))
            self.assertEqual([r["id"] for r in styles.listing()], ["defleur-house"])
            row = styles.install(self.style_pack(), "novairecito@example.test")
            self.assertEqual((row["selectable"], row["publisher"]), (False, "novairecito@example.test"))
            self.assertEqual([r["id"] for r in styles.listing()], ["defleur-house"])   # not offered before its test render
            with self.assertRaisesRegex(styles.StyleError, "hasn't passed its test render"):
                styles.resolve("test-window", "1")
            self.assertEqual(styles.install(self.style_pack(), "again")["sha256"], row["sha256"])   # same bytes: no-op
            with self.assertRaisesRegex(styles.StyleError, "bump version"):
                styles.install(self.style_pack(name="Changed"))
            styles.record_test("test-window", "1", {"pass": True})
            self.assertEqual(styles.resolve("test-window")["version"], "1")
            styles.install(self.style_pack(version=2, name="Second"))
            styles.record_test("test-window", "2", {"pass": False, "reason": "caption doesn't fit"})
            self.assertEqual(styles.resolve("test-window")["version"], "1")   # newest that PASSED
            styles.record_test("test-window", "2", {"pass": True})
            self.assertEqual(styles.resolve("test-window")["version"], "2")
            self.assertEqual(styles.resolve("test-window", "1")["version"], "1")   # older versions stay selectable
            styles.retire("test-window", "2")
            self.assertEqual([(r["id"], r["version"]) for r in styles.listing()], [("defleur-house", "1"), ("test-window", "1")])
            self.assertTrue(styles.resolve("test-window", "2", allow_untested=True))   # old Shorts keep resolving their version
            with self.assertRaisesRegex(styles.StyleError, "can't be retired"):
                styles.retire("defleur-house", None)

    def test_style_rules_replace_house_text_only_when_a_style_is_chosen(self):
        spec = json.loads(self.style_pack()["files"]["style.json"])
        g = self._mcp_py("""
import styles
house_g, house_c = styles.apply_rules(mcp_server.GUIDE, mcp_server.MOTION_CONTRACT, None)
spec = styles.validate_spec(json.loads(sys.argv[2]))
g, c = styles.apply_rules(mcp_server.GUIDE, mcp_server.MOTION_CONTRACT, {"id": "test-window", "version": "1", "spec": spec, "style_md": "# rules"})
print(json.dumps({"same": house_g is mcp_server.GUIDE and house_c is mcp_server.MOTION_CONTRACT, "captions": c["captions"],
                  "approval": g["style"]["approval"], "md": g["style"]["STYLE.md"], "loop": g["style"]["loop_edges"], "house_page": mcp_server.MOTION_CONTRACT["page_rules"][-1],
                  "house_captions": mcp_server.MOTION_CONTRACT["captions"]}))
""", json.dumps(spec))
        self.assertTrue(g["same"])                                             # no style: the very same house objects
        self.assertEqual(g["captions"], "Window captions in y 1360-1560.")
        self.assertEqual(g["approval"], "Show title and tagline with 2 alternates each.")
        self.assertEqual(g["md"], "# rules")
        self.assertIn("never fades the picture", g["loop"])                    # wizard-os#1168: overrides any STYLE.md fade line
        self.assertIn("1220-1460", g["house_page"])                           # the house text itself is untouched
        self.assertIn("green spoken word", g["house_captions"])

    def test_style_pacing_and_slots_refused_with_reasons(self):
        import styles
        spec = styles.validate_spec(json.loads(self.style_pack(inserts={"box": [0, 650, 1080, 680], "pacing": {
            "min_s": 3.5, "max_s": 4.0, "share_min": 0.3, "share_max": 0.45, "first_by_s": 4.0, "min_gap_s": 1.0, "max_per_s": 6.0}})["files"]["style.json"]))
        ok = {"inserts": [{"start": 3.0, "end": 6.8, "asset": "assets/a.png"}, {"start": 11.0, "end": 14.8, "asset": "assets/b.png"}]}
        self.assertEqual(styles.pacing_problems(ok, spec, 20.35), [])
        bad = styles.pacing_problems({"inserts": [{"start": 6.0, "end": 7.0, "asset": "assets/a.png"}, {"start": 7.5, "end": 11.5, "asset": "assets/b.mp4"}]}, spec, 20.35)
        text = " | ".join(bad)
        for must in ("holds 1.00 s", "still images", "0.50 s apart", "starts at 6.00 s"):
            self.assertIn(must, text)
        self.assertIn("needs image inserts", styles.pacing_problems({"inserts": []}, spec, 20.0)[0])
        self.assertEqual(styles.check_slots(spec, {"title": "Who You Really Fell For", "tagline": "Hint: not them."})["tagline"], "Hint: not them.")
        with self.assertRaisesRegex(styles.StyleError, "slot 'tagline' is required"):
            styles.check_slots(spec, {"title": "Who You Really Fell For"})
        with self.assertRaisesRegex(styles.StyleError, "joins must be"):
            styles.check_joins([5.0, 2.0])

    def test_style_reference_test_render_window_layers_inserts_captions_finish(self):
        """The fixed reference test render: window, layers, insert box with fades, karaoke captions, punch-in, -14 LUFS."""
        import styles
        import workflow
        spec = styles.validate_spec(json.loads(self.style_pack()["files"]["style.json"]))
        house = json.loads((workflow.UPSTREAM_ROOT / workflow.DEFAULTS[0]).read_text())["caption"]
        house["font_path"] = styles.resolve_font(house["font_match"], "house")
        with tempfile.TemporaryDirectory(dir=self.root) as temp:
            si = Path(temp) / "si.json"
            si.write_text(json.dumps({"spec": spec, "caption_style": styles.caption_style(spec, house)}))
            out = Path(temp) / "render"
            subprocess.run([workflow.HELPER_PYTHON, "-I", str(workflow.APP_ROOT / "style_render.py"), "test", str(si), str(out),
                            "--caption-dir", str(workflow.helper("encode").parent)], check=True, timeout=600, capture_output=True)
            result = json.loads((out / "test-result.json").read_text())
            self.assertTrue(result["pass"], result)
            self.assertTrue(all(result["checks"].values()), result["checks"])
            self.assertLessEqual(abs(result["loudness"]["integrated_lufs"] + 14), 0.5)
            self.assertLessEqual(result["loudness"]["true_peak_dbtp"], -1.5)
            ledger = json.loads((out / "layout-ledger.json").read_text())
            self.assertEqual(ledger["rect"], [0, 660, 1080, 608])
            self.assertEqual(ledger["fit"], [1080, 608, 0, 0])
            self.assertEqual(ledger["text_layers"]["title"]["top"], 330)
            self.assertEqual(ledger["text_layers"]["tagline"]["top"], 560 if ledger["text_layers"]["title"]["lines"] == 2 else 470)
            self.assertGreater(ledger["punched_frames"], 0)
            self.assertEqual(ledger["inserts"][0]["picture_box"], [0, 686, 1080, 608])   # 16:9 still contain-fitted in the 1080x680 box
            live = json.loads((out / "live-check.json").read_text())
            self.assertTrue(all(r["window_psnr_db"] >= 25 for r in live["samples"] if r["insert"] is None))
            # wizard-os#1168: Shorts loop. The pack asks for a 0.3 s fade in and 0.4 s fade out; neither is applied.
            self.assert_loops_without_fades(out / "final.mp4")
            self.assertEqual(ledger["finish"]["applied"]["picture_fade_s"], [0.0, 0.0])
            self.assertEqual(ledger["finish"]["applied"]["pack_fades_ignored_s"], [0.3, 0.4])
            self.assertEqual(ledger["insert_fades_s"], [0.3, 0.3])                        # insert fades stay
            # audio keeps the edit's exact sample count through the finish
            with wave.open(str(out / "edited.wav")) as a, wave.open(str(out / "finished.wav")) as b:
                self.assertEqual(a.getnframes(), b.getnframes())

    def test_multi_cut_joins_punch_in_and_out_at_every_join(self):
        """wizard-os#1262: a multi-cut Short joins up to 16 ranges; the window picture punches in at the first join, out at
        the second, and so on, so every join is a visible cut. One join is as before (plain, then punched to the end)."""
        import styles
        import workflow
        import style_render
        self.assertEqual(styles.check_joins([float(k) for k in range(1, 16)]), [float(k) for k in range(1, 16)])
        with self.assertRaisesRegex(styles.StyleError, "up to 15"):
            styles.check_joins([float(k) for k in range(1, 17)])
        self.assertEqual([style_render.punched_at(i, [48], 1.08) for i in (0, 47, 48, 95)], [False, False, True, True])
        self.assertEqual([style_render.punched_at(i, [24, 48, 72], 1.08) for i in (0, 23, 24, 47, 48, 71, 72, 95)],
                         [False, False, True, True, False, False, True, True])
        self.assertFalse(style_render.punched_at(30, [24], 1.0))                   # no punch_in: never punched
        spec = styles.validate_spec(json.loads(self.style_pack()["files"]["style.json"]))
        house = json.loads((workflow.UPSTREAM_ROOT / workflow.DEFAULTS[0]).read_text())["caption"]
        house["font_path"] = styles.resolve_font(house["font_match"], "house")
        with tempfile.TemporaryDirectory(dir=self.root) as temp:
            si = Path(temp) / "si.json"
            si.write_text(json.dumps({"spec": spec, "caption_style": styles.caption_style(spec, house), "joins": [1.0, 2.0, 3.0]}))
            out = Path(temp) / "render"
            subprocess.run([workflow.HELPER_PYTHON, "-I", str(workflow.APP_ROOT / "style_render.py"), "test", str(si), str(out),
                            "--caption-dir", str(workflow.helper("encode").parent)], check=True, timeout=600, capture_output=True)
            result = json.loads((out / "test-result.json").read_text())
            self.assertTrue(result["pass"], result)                                 # the check's own reference punches the same frames
            ledger = json.loads((out / "layout-ledger.json").read_text())
            self.assertEqual(ledger["join_source_frames"], [24, 48, 72])
            self.assertEqual(ledger["punched_frames"], 48)                          # 1-2 s and 3-4 s of the 4 s edit

    def test_style_light_serif_captions_pass_the_caption_check(self):
        """A lowercase light serif (Playfair Display Italic, 48 px, one word per cue) passes: ink is counted, not averaged
        over the band, so a short cue like "is" in a thin face is seen as drawn (the tester's v1/v2 Window Noir failed)."""
        import styles
        import workflow
        import style_render
        light = json.loads(self.style_pack()["files"]["style.json"])
        light["preset"]["caption"].update(font="Playfair Display:style=Italic", font_size_px=48, uppercase=False, max_words=1,
                                          text_color="#E8DCC4")
        spec = styles.validate_spec(light)
        house = json.loads((workflow.UPSTREAM_ROOT / workflow.DEFAULTS[0]).read_text())["caption"]
        house["font_path"] = styles.resolve_font(house["font_match"], "house")
        cs = styles.caption_style(spec, house)
        self.assertEqual(style_render.cue_ink_min(cs), int(0.03 * (48 * 0.8 * 0.85) ** 2))
        with tempfile.TemporaryDirectory(dir=self.root) as temp:
            si = Path(temp) / "si.json"
            si.write_text(json.dumps({"spec": spec, "caption_style": cs}))
            out = Path(temp) / "render"
            subprocess.run([workflow.HELPER_PYTHON, "-I", str(workflow.APP_ROOT / "style_render.py"), "test", str(si), str(out),
                            "--caption-dir", str(workflow.helper("encode").parent)], check=True, timeout=600, capture_output=True)
            live = json.loads((out / "live-check.json").read_text())
            self.assertTrue(live["caption_band_changes_with_cues"], [(r["t"], r["band_ink_px"]) for r in live["samples"]])
            self.assertTrue(live["pass"])
            on = [r["band_ink_px"] for r in live["samples"] if r["cue_on"] and r["insert"] is None]
            off = [r["band_ink_px"] for r in live["samples"] if not r["cue_on"] and r["insert"] is None]
            self.assertGreaterEqual(min(on), live["cue_ink_min_px"])
            self.assertLessEqual(max(off or [0]), style_render.BAND_EMPTY_MAX)

    def test_window_style_final_render_stage_and_house_untouched(self):
        """final-render with a window style input renders natively; without it the stage input is the house one, unchanged."""
        import styles
        from client import Client
        client = Client(f"http://127.0.0.1:{self.server.server_port}", self.token)
        words = [{"word": " hello", "start": 0.1, "end": 0.45, "probability": .9}, {"word": " there", "start": 0.6, "end": 1.0, "probability": .9},
                 {"word": " world", "start": 1.2, "end": 1.8, "probability": .9}]
        url, _ = self.fake_transcriber(words)
        pid = client.upload(self.source)["id"]
        src = self.stage(pid, "source-audio", {})
        asm = self.stage(pid, "pcm-assemble", {"audio_job": src["id"], "segments": [{"start_s": 0, "end_s": 2, "reason": "whole take"}]})
        with patch.dict(os.environ, {"TRANSCRIBER_URL": url}):
            easr = self.stage(pid, "asr", {"audio_job": asm["id"], "language": "en"})
        crop = self.stage(pid, "face-crop", {"assemble_job": asm["id"]})
        spec = styles.validate_spec(json.loads(self.style_pack(inserts={"box": [0, 650, 1080, 680], "fade_in_s": 0.2, "fade_out_s": 0.2})["files"]["style.json"]))
        style = {"id": "test-window", "version": "1", "sha256": "a" * 64, "spec": spec, "slots": {"title": "Who You Really Fell For", "tagline": "Hint: not them."},
                 "joins": [1.0]}
        base = {"assemble_job": asm["id"], "crop_job": crop["id"], "edited_asr_job": easr["id"]}
        self.assertEqual(self.request("POST", f"/v1/projects/{pid}/stages/final-render",
                                      json.dumps({**base, "style": {**style, "slots": {"title": "x"}}}))[0], 422)   # tagline required
        # Insert plan (no index.html, no beats), as submit_motion sends it for a window style.
        still = subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=640x360", "-frames:v", "1", "-f", "image2pipe", "-c:v", "png", "-"],
                               check=True, capture_output=True).stdout
        import base64
        status, motion_st = self.request("POST", f"/v1/projects/{pid}/motion", json.dumps({
            "files": {"assets/still.png": {"base64": base64.b64encode(still).decode()}}, "native": True,
            "plan": {"beats": [], "inserts": [{"start": 0.5, "end": 1.2, "asset": "assets/still.png", "fit": "contain", "reason": "the line"}]}}))
        self.assertEqual(status, 201, motion_st)
        with patch.dict(os.environ, {"TRANSCRIBER_URL": url}):
            render = self.stage(pid, "final-render", {**base, "style": {**style, "composition_sha256": motion_st["composition_sha256"]}})
        rs = render["result"]["summary"]
        self.assertEqual((rs["width"], rs["height"]), (1080, 1920))
        self.assertEqual(rs["style"]["slots"]["tagline"], "Hint: not them.")
        self.assertTrue(all(v is True for k, v in rs["checks"].items() if k != "min_source_region_correlation"), rs["checks"])
        self.assertGreaterEqual(rs["checks"]["min_source_region_correlation"], 0.9)
        self.assertEqual(rs["motion_layer"]["inserts"], 1)
        names = {a["name"] for a in render["result"]["artifacts"]}
        self.assertTrue({"final.mp4", "layout-ledger.json", "live-check.json", "media-verification.json", "final-integrity.json"} <= names)
        # The house stage input has no style key and keeps James' encode.py path.
        house = self.stage(pid, "final-render", base)
        self.assertNotIn("style", house["result"]["summary"])
        self.assertNotIn("layout-ledger.json", {a["name"] for a in house["result"]["artifacts"]})
        # wizard-os#1168: neither the window Short (its pack asks for end fades) nor the house Short fades at either end.
        for job, name in ((render, "w1168"), (house, "h1168")):
            client.stage_bundle(job["id"], self.root / name)
            self.assert_loops_without_fades(self.root / name / "final.mp4")

    def test_end_prompt_on_the_last_frames_in_window_and_house_renders(self):
        """wizard-os#1266: render_final options.end_prompt draws "Full discussion" + a down arrow over the last 2.5 s,
        hard on and off, clear of the captions, the text layers and YouTube's bottom 22%; not on the first frame."""
        import end_prompt
        import styles
        from client import Client
        self.assertIsNone(end_prompt.parse(None))
        self.assertIsNone(end_prompt.parse(False))
        self.assertEqual(end_prompt.parse(True), {"text": "Full discussion"})
        self.assertEqual(end_prompt.parse({"text": " Whole  talk "}), {"text": "Whole talk"})
        for bad in ({"text": ""}, {"text": "x" * 33}, {"colour": "red"}, "yes", 1):
            with self.assertRaises(ValueError):
                end_prompt.parse(bad)
        self.assertEqual(end_prompt.start_frame(120, "24/1"), 60)
        self.assertEqual(end_prompt.start_frame(30, "30000/1001"), 1)   # shorter than 2.5 s: never the first frame
        source = self.root / "source-1266.mp4"
        subprocess.run(["/usr/bin/ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=24",
                        "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-t", "5",
                        "-c:v", "libx264", "-threads", "1", "-c:a", "aac", "-movflags", "+faststart", str(source)], check=True, timeout=30)
        client = Client(f"http://127.0.0.1:{self.server.server_port}", self.token)
        words = [{"word": f" w{k}", "start": 0.1 + 0.5 * k, "end": 0.45 + 0.5 * k, "probability": .9} for k in range(9)]
        url, _ = self.fake_transcriber(words)
        pid = client.upload(source)["id"]
        src = self.stage(pid, "source-audio", {})
        asm = self.stage(pid, "pcm-assemble", {"audio_job": src["id"], "segments": [{"start_s": 0, "end_s": 5, "reason": "whole take"}]})
        with patch.dict(os.environ, {"TRANSCRIBER_URL": url}):
            easr = self.stage(pid, "asr", {"audio_job": asm["id"], "language": "en"})
        crop = self.stage(pid, "face-crop", {"assemble_job": asm["id"]})
        base = {"assemble_job": asm["id"], "crop_job": crop["id"], "edited_asr_job": easr["id"]}
        for bad in (True, {"text": ""}, {"text": "ok", "size": 3}):
            self.assertEqual(self.request("POST", f"/v1/projects/{pid}/stages/final-render",
                                          json.dumps({**base, "end_prompt": bad}))[0], 422, bad)
        spec = styles.validate_spec(json.loads(self.style_pack(inserts={"box": [0, 650, 1080, 680], "fade_in_s": 0.2,
                                                                         "fade_out_s": 0.2})["files"]["style.json"]))
        style = {"id": "test-window", "version": "1", "sha256": "a" * 64, "spec": spec, "joins": [],
                 "slots": {"title": "Who You Really Fell For", "tagline": "Hint: not them."}}
        prompt = {"text": "Full discussion"}
        window = self.stage(pid, "final-render", {**base, "style": style, "end_prompt": prompt})
        house = self.stage(pid, "final-render", {**base, "end_prompt": prompt})
        plain = self.stage(pid, "final-render", base)
        self.assertNotIn("end_prompt", plain["result"]["summary"])          # not asked: nothing drawn, nothing reported
        self.assertNotIn("end_prompt_shown", plain["result"]["summary"]["checks"])
        for job, name, avoid in ((window, "w1266", "layout"), (house, "h1266", "house")):
            with self.subTest(render=name):
                rs = job["result"]["summary"]
                self.assertTrue(all(v is True for k, v in rs["checks"].items() if k != "min_source_region_correlation"), rs["checks"])
                ep = rs["end_prompt"]
                self.assertTrue(ep["pass"] and ep["shown_to_the_end"] and ep["absent_before"], ep)
                self.assertEqual((ep["start_frame"], ep["last_frame"]), (60, 119))   # 5 s at 24 fps: the last 2.5 s
                self.assertIn("0", ep["match_off"])                                  # the first frame was checked: clean
                x, y, w, h = ep["box"]
                self.assertLessEqual(y + h, round(1920 * 0.78))                       # above YouTube's bottom UI
                client.stage_bundle(job["id"], self.root / name)
                folder = self.root / name
                cap = json.loads((folder / "caption-style.json").read_text())["safe_rect"]
                boxes = [cap]
                if avoid == "layout":
                    ledger = json.loads((folder / "layout-ledger.json").read_text())
                    boxes += [v["ink_box"] for v in ledger["text_layers"].values() if v.get("ink_box")]
                    self.assertEqual(ledger["end_prompt"]["box"], ep["box"])
                for b in boxes:
                    self.assertTrue(y + h <= b[1] or y >= b[3] or x + w <= b[0] or x >= b[2], (ep["box"], b))
                self.assert_loops_without_fades(folder / "final.mp4")


class LiveFacesAndCaptionWordsTests(unittest.TestCase):
    """wizard-os#1128: trickster #4 ended on a marble bust (the face audit counted the statue as a face, 19/19 samples),
    and its captions read "IS IT COHERENT? WHAT'S THE WORLD" for the spoken "coherent with the world"."""

    def test_a_face_that_never_moves_is_not_a_person(self):
        code = r"""
import json, sys
sys.path.insert(0, sys.argv[1])
import numpy as np
import face_audit
rng = np.random.default_rng(1128)
W = 1920
bust, person = [100.0, 300.0, 80.0, 110.0], [900.0, 200.0, 200.0, 260.0]
base = rng.uniform(0, 255, (270, 480)).astype("float32")
found, greys, times = {}, {}, {}
k = face_audit.GREY_WIDTH / W
for n in range(8):
    f = n * 12
    g = base.copy()
    y0, x0 = int(person[1] * k), int(person[0] * k)
    g[y0:y0 + 70, x0:x0 + 50] = rng.uniform(0, 255, (70, 50))   # the person talks: their face changes every sample
    g += rng.normal(0, 0.4, g.shape).astype("float32")          # the bust's pixels only carry codec-like noise
    jitter = 0.4 * (n % 2)                                      # the detector's own box jitter is not movement
    found[f] = [person + [0.9], [bust[0] + jitter, bust[1], bust[2] - jitter, bust[3], 0.9]]
    greys[f], times[f] = g, f / 24
still = face_audit.still_faces(found, greys, times, W)
two = {f: found[f] for f in list(found)[:2]}
moved = {f: [[bust[0] + 10 * (i % 2), bust[1], bust[2], bust[3], 0.9]] for i, f in enumerate(found)}
print(json.dumps({"still": sorted(still), "bust": sorted((f, 1) for f in found),
                  "two": sorted(face_audit.still_faces(two, greys, times, W)),
                  "moved": sorted(face_audit.still_faces(moved, {f: base for f in found}, times, W))}))
"""
        py = "/opt/venv/bin/python" if Path("/opt/venv/bin/python").exists() else sys.executable
        out = subprocess.run([py, "-I", "-c", code, str(Path(__file__).resolve().parent)], capture_output=True, text=True)
        if out.returncode and "No module named" in out.stderr:
            self.skipTest("numpy/OpenCV not installed in this Python")
        self.assertEqual(out.returncode, 0, out.stderr[-2000:])
        r = json.loads(out.stdout.strip().splitlines()[-1])
        self.assertEqual(r["bust"], r["still"])  # every bust sighting, never the person
        self.assertEqual([], r["two"])           # seen only twice in one place: too little to call it still
        self.assertEqual([], r["moved"])         # a real move of the whole face counts

    def test_a_still_head_that_talks_is_a_person(self):
        """wizard-os#1268: James looking down while he talks (head still, only the mouth moving) was called "a face that
        never moves" in 88 of 90 samples: the mouth barely changes the mean of the whole face box. A changing part of the
        face (one grid cell well above the frame's own noise) is movement; a bust's codec noise is not."""
        code = r"""
import json, sys
sys.path.insert(0, sys.argv[1])
import numpy as np
import face_audit
rng = np.random.default_rng(1268)
W = 1920
bust, person = [100.0, 300.0, 120.0, 160.0], [900.0, 200.0, 360.0, 480.0]
base = rng.uniform(0, 255, (270, 480)).astype("float32")
k = face_audit.GREY_WIDTH / W
found, greys, times = {}, {}, {}
px, py, pw, ph = (int(v * k) for v in person)
for n in range(12):
    f = n * 12
    g = base.copy()
    # only the mouth (a small patch low in the face) changes; the whole-box mean stays under STILL_PATCH_DIFF
    y0, y1, x0, x1 = py + int(ph * 0.74), py + int(ph * 0.80), px + int(pw * 0.42), px + int(pw * 0.58)
    g[y0:y1, x0:x1] = rng.uniform(0, 255, (y1 - y0, x1 - x0))
    g += rng.normal(0, 0.4, g.shape).astype("float32")
    found[f] = [person + [0.9], bust + [0.9]]
    greys[f], times[f] = g, f / 24
pairs = [(a, b) for a, b in zip(sorted(found), sorted(found)[1:])]
means = [face_audit.region_diff(greys[a], greys[b], person, W) for a, b in pairs]
still = face_audit.still_faces(found, greys, times, W)
print(json.dumps({"still": sorted(still), "bust": sorted((f, 1) for f in found), "mean_max": max(means)}))
"""
        py = "/opt/venv/bin/python" if Path("/opt/venv/bin/python").exists() else sys.executable
        out = subprocess.run([py, "-I", "-c", code, str(Path(__file__).resolve().parent)], capture_output=True, text=True)
        if out.returncode and "No module named" in out.stderr:
            self.skipTest("numpy/OpenCV not installed in this Python")
        self.assertEqual(out.returncode, 0, out.stderr[-2000:])
        r = json.loads(out.stdout.strip().splitlines()[-1])
        import face_audit
        self.assertLess(r["mean_max"], face_audit.STILL_PATCH_DIFF)   # the old whole-box rule alone called it still
        self.assertEqual(r["bust"], r["still"])  # the talking person is live; the bust is still ignored

    def test_a_flickering_bust_on_a_black_studio_stays_still(self):
        """wizard-os#1275: the still rule stays 0.12.7's. A bust's codec flicker and camera noise (about 0.8 grey levels
        in a cell, on a flat black studio whose frame noise reads 0) never makes it a person: two earlier tries that
        loosened the rule for a calm speaker framed exactly this bust (tester rounds 1 and 2)."""
        code = r"""
import json, sys
sys.path.insert(0, sys.argv[1])
import numpy as np
import face_audit
rng = np.random.default_rng(1275)
W = 1920
bust = [100.0, 300.0, 120.0, 160.0]
k = face_audit.GREY_WIDTH / W
base = np.full((270, 480), 8.0, dtype="float32")             # a flat near-black studio: the frame's noise is 0
bx, by, bw, bh = (int(v * k) for v in bust)
base[by:by + bh, bx:bx + bw] = rng.uniform(120, 230, (bh, bw))  # a lit marble bust
found, greys, times = {}, {}, {}
for n in range(16):
    f = n * 12
    g = base.copy()
    g[by:by + bh, bx:bx + bw] += rng.normal(0, 1.0, (bh, bw)).astype("float32")  # flicker on it, every sample
    if n % 2:  # and now and then a blocky codec refresh in one place of it
        g[by:by + bh // 4, bx:bx + bw // 4] += 0.9
    found[f] = [bust + [0.9]]
    greys[f], times[f] = g, f / 24
pairs = list(zip(sorted(found), sorted(found)[1:]))
cells = [face_audit.cell_change(greys[a], greys[b], bust, W) for a, b in pairs]
still = face_audit.still_faces(found, greys, times, W)
print(json.dumps({"still": sorted(still), "bust": sorted((f, 0) for f in found), "cell": sorted(cells)[len(cells) // 2]}))
"""
        py = "/opt/venv/bin/python" if Path("/opt/venv/bin/python").exists() else sys.executable
        out = subprocess.run([py, "-I", "-c", code, str(Path(__file__).resolve().parent)], capture_output=True, text=True)
        if out.returncode and "No module named" in out.stderr:
            self.skipTest("numpy/OpenCV not installed in this Python")
        self.assertEqual(out.returncode, 0, out.stderr[-2000:])
        r = json.loads(out.stdout.strip().splitlines()[-1])
        self.assertGreater(r["cell"], 0.7)             # it flickers as much as the tester's noisy busts
        self.assertEqual(r["bust"], r["still"])        # and is still ignored in every sample

    def test_speaker_x_frames_the_speaker_never_the_bust(self):
        """wizard-os#1275: framing speaker_x (where an earlier render framed the speaker) frames the still face at that
        place, even one the motion check took for a picture; every other face (the bust, even when noise made it look
        live) is set aside, and a sample with nobody at the place frames nobody."""
        import face_audit
        import workflow
        W = 1920
        bust, speaker, other = [100.0, 300.0, 120.0, 160.0, 0.9], [1180.0, 250.0, 140.0, 180.0, 0.9], [600.0, 260.0, 150.0, 190.0, 0.9]

        def run(speaker_x):
            found = {0: [], 12: [], 24: [other]}
            ignored = {0: [bust, speaker], 12: [bust, speaker], 24: [bust, speaker]}
            placed = face_audit.frame_at_speaker(found, ignored, speaker_x, W)
            return found, ignored, placed

        found, ignored, placed = run(1250)
        self.assertEqual(placed, {0, 12, 24})
        self.assertEqual(found[0], [speaker])
        self.assertEqual(ignored[0], [bust])          # the bust is never framed
        self.assertEqual(found[24], [speaker])        # nor a face elsewhere that looked live (a bust in camera noise)
        self.assertIn(other, ignored[24])
        found = {0: [bust]}
        ignored = {0: []}
        self.assertEqual(face_audit.frame_at_speaker(found, ignored, 1250, W), {0})
        self.assertEqual(found[0], [])                # nobody at the known place: a bust that looked live is not framed
        found, ignored, placed = run(None)            # no known place: the motion check alone, as before
        self.assertEqual(placed, set())
        self.assertEqual((found[0], found[24]), ([], [other]))
        found, ignored, placed = run(1700)            # a known place where nobody sits frames nobody
        self.assertEqual(placed, {24})
        self.assertEqual((found[0], found[12], found[24]), ([], [], []))
        src = __import__("inspect").getsource(face_audit.main)
        for must in ("frame_at_speaker(", "framed_at_speaker_x", "still_spots", "known speaker place"):
            self.assertIn(must, src)
        workflow._framing({"speaker_x": 1234.5}, 3)
        for bad in (-1, "left", True, 30000):
            with self.assertRaises(workflow.Rejected):
                workflow._framing({"speaker_x": bad}, 3)

    def test_speaker_places_frame_each_camera_angle_at_its_own_place(self):
        """wizard-os#1336: the TSR cross-cut. James sits at x 598 on his camera, Novaire at x 1400 on his, with the
        marble bust at the left of Novaire's camera. framing.speaker_x as a list frames, in every sample, the face at
        whichever known place has one (Novaire though the motion check called him still); the bust and a picture at no
        known place are set aside; a place from one angle never frames the other angle (James's place alone framed
        nobody on Novaire's camera: the refusal on trickster #3)."""
        import face_audit
        import workflow
        W = 1920
        bust, novaire = [240.0, 300.0, 120.0, 160.0, 0.9], [1330.0, 250.0, 140.0, 180.0, 0.9]
        james, picture = [528.0, 240.0, 150.0, 190.0, 0.9], [1650.0, 200.0, 120.0, 170.0, 0.9]

        def run(places):
            found = {0: [], 12: [], 24: [james], 36: [james]}               # James is live; Novaire calm
            ignored = {0: [bust, novaire], 12: [bust, novaire], 24: [picture], 36: [picture]}
            at = face_audit.frame_at_places(found, ignored, places, W)
            return found, ignored, at

        found, ignored, at = run([598, 1400])
        self.assertEqual(at, {0: 1, 12: 1, 24: 0, 36: 0})                   # which place framed each sample
        self.assertEqual((found[0], found[12], found[24]), ([novaire], [novaire], [james]))
        self.assertEqual(ignored[0], [bust])                                 # the bust is never framed
        self.assertEqual(ignored[24], [picture])                             # nor a picture at no known place
        found, ignored, at = run([598])                                      # James's place alone (trickster #3)
        self.assertEqual((found[0], found[12]), ([], []))
        self.assertEqual(at, {24: 0, 36: 0})
        found = {0: [bust]}                                                  # a bust that looked live, nobody else
        self.assertEqual(face_audit.frame_at_places(found, {0: []}, [598, 1400], W), {})
        self.assertEqual(found[0], [])
        near_pic = [1585.0, 200.0, 120.0, 170.0, 0.9]                        # a picture 245 px from Novaire's place
        found = {0: []}
        self.assertEqual(face_audit.frame_at_places(found, {0: [near_pic]}, [598, 1400], W), {})
        self.assertEqual(found[0], [])                                       # is not him (James's camera, no face)
        both = {0: [james]}                                                  # faces at two places: the live one
        self.assertEqual(face_audit.frame_at_places(both, {0: [novaire]}, [598, 1400], W), {0: 0})
        self.assertEqual(face_audit.speaker_places(1250), [1250.0])
        self.assertEqual(face_audit.speaker_places([598, 1400.5]), [598.0, 1400.5])
        self.assertEqual(face_audit.speaker_places(None), [])
        workflow._framing({"speaker_x": [598, 1400]}, 3)
        workflow._framing({"speaker_x": 1234.5}, 3)
        for bad in ([], [598, "x"], [True], [1] * 9, [30000]):
            with self.assertRaises(workflow.Rejected):
                workflow._framing({"speaker_x": bad}, 3)
        src = __import__("inspect").getsource(face_audit.main)
        for must in ("frame_at_places(", "picture_cuts(", "camera_cuts", "source_spans", "output_time(", "face_spots"):
            self.assertIn(must, src)

    def test_a_camera_cut_is_found_to_the_frame_and_movement_is_not_a_cut(self):
        """wizard-os#1336: between two samples framed at different known places, the camera cut is the one frame where
        the whole picture changes; a person moving or camera noise is never taken for a cut. output_time maps the cut's
        source frame to the output frame that first shows it (the edit map's per-frame source indices)."""
        import face_audit
        code = r"""
import json, subprocess, sys, tempfile
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import face_audit
d = Path(tempfile.mkdtemp())
src = d / "cut.mp4"
# 24 frames of one dark set with a moving box (a person), then a different set from frame 17 on, with camera noise
subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=c=0x202020:s=320x180:r=24:d=1",
                "-f", "lavfi", "-i", "color=c=0x806040:s=320x180:r=24:d=1", "-filter_complex",
                "[0:v]drawbox=x='20+t*60':y=40:w=60:h=80:color=0x909090:t=fill[a];"
                "[a][1:v]overlay=enable='gte(n,17)',noise=alls=6:allf=t,format=yuv420p[v]",
                "-map", "[v]", "-c:v", "libx264", "-bf", "0", "-f", "mov", str(src)], check=True)
cuts = face_audit.picture_cuts(src, [(2, 22), (2, 14)], 320, 180)
edit = {"source_frame_indices": list(range(100, 124))}
seg = {"start_s": 100 / 24, "end_s": 124 / 24, "output_start": 0.0, "output_end": 1.0}
print(json.dumps({"cut": cuts[(2, 22)], "moving": cuts[(2, 14)], "out": face_audit.output_time(edit, seg, 112, 24),
                  "linear": face_audit.output_time({}, seg, 112, 24)}))
"""
        py = "/opt/venv/bin/python" if Path("/opt/venv/bin/python").exists() else sys.executable
        out = subprocess.run([py, "-I", "-c", code, str(Path(face_audit.__file__).resolve().parent)], capture_output=True, text=True)
        if out.returncode and "No module named" in out.stderr:
            self.skipTest("numpy/OpenCV not installed in this Python")
        self.assertEqual(out.returncode, 0, out.stderr[-2000:])
        r = json.loads(out.stdout.strip().splitlines()[-1])
        self.assertEqual(r["cut"], 17)
        self.assertIsNone(r["moving"])
        self.assertAlmostEqual(r["out"], 0.5)
        self.assertAlmostEqual(r["linear"], 0.5)

    def test_face_audit_drops_still_faces_and_gives_a_faceless_segment_its_own_failing_setup(self):
        import inspect
        import face_audit
        src = inspect.getsource(face_audit.main)
        for must in ("still_faces(found, greys", "still_faces_ignored", "no live face found", "no face found: centered crop",
                     '"live_faces_only": True',
                     "bool(seg_boxes[u]) != bool(seg_boxes[current[-1]])"):
            self.assertIn(must, src)

    def test_caption_words_fix_a_misheard_run_and_keep_the_edited_timing(self):
        from editing import Rejected, map_caption_words, parse_caption_words, reconcile_caption_words
        heard = [{"word": w, "start": round(1 + i * 0.4, 3), "end": round(1.3 + i * 0.4, 3)}
                 for i, w in enumerate("is it coherent? what's the world, and that's where it gets fun".split())]
        # the reference transcript in SOURCE seconds; the cut removed 6.3-7.0 s ("right?") and the edit starts at 2.0 s
        ref_src = [{"word": w, "start_s": round(3 + i * 0.4, 3), "end_s": round(3.3 + i * 0.4, 3)}
                   for i, w in enumerate("Is it coherent with the world? And that's".split())]
        ref_src.append({"word": "right?", "start_s": 6.4, "end_s": 6.8})
        ref_src += [{"word": w, "start_s": round(7.2 + i * 0.4, 3), "end_s": round(7.5 + i * 0.4, 3)}
                    for i, w in enumerate("where it gets fun.".split())]
        segments = [{"start_s": 2.0, "end_s": 6.3, "output_start": 0.0}, {"start_s": 7.0, "end_s": 12.0, "output_start": 4.3}]
        ref = map_caption_words(parse_caption_words(ref_src), segments)
        self.assertNotIn("right?", [w["word"] for w in ref])  # cut words never come back
        fixed, report = reconcile_caption_words(heard, ref)
        self.assertEqual("Is it coherent with the world? And that's where it gets fun.", " ".join(w["word"] for w in fixed))
        self.assertEqual([{"heard": "what's", "caption": "with", "edited_start_s": 2.2, "edited_end_s": 2.5}], report["replaced"])
        self.assertEqual([w["start"] for w in heard], [w["start"] for w in fixed])  # timing from the edited audio
        # a run far away in time, or a long disagreement, is left as heard
        far = [{**w, "start": w["start"] + 30, "end": w["end"] + 30} for w in ref]
        self.assertEqual(["is", "it", "coherent?", "what's"], [w["word"] for w in reconcile_caption_words(heard, far)[0]][:4])
        for bad in ([{"word": "x", "start_s": 2, "end_s": 1}], [{"word": "", "start_s": 0, "end_s": 1}], {"w": 1},
                    [{"word": "x", "start_s": 0, "end_s": 1, "extra": 1}]):
            with self.assertRaises(Rejected):
                parse_caption_words(bad)

    def test_render_final_takes_caption_words_into_the_final_render_stage(self):
        import inspect
        import workflow
        server = (Path(__file__).resolve().parent / "mcp_server.py").read_text()  # needs the venv's mcp to import
        self.assertRegex(server, r'"caption_words",\s*"end_prompt"\}')   # render_final's option set (end_prompt: wizard-os#1266)
        self.assertIn('body["caption_words"] = run["params"]["caption_words"]', server)
        self.assertIn("_referenced(ctx, value, words, mapped)", inspect.getsource(workflow._final_render))
        # the motion render burns the full capture's own timeline: it must carry the same caption words
        self.assertIn("_referenced(ctx, value, words, mapped, write=False)", inspect.getsource(workflow._motion_root))


if __name__ == "__main__":
    unittest.main(verbosity=2)
