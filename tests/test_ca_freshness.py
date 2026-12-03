"""Freshness pipeline tests. Fixtures only: no official bulk download."""

from __future__ import annotations

import hashlib
import io
import json
import os
import sys
import zipfile
from pathlib import Path
from urllib.error import HTTPError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import unittest

from ca_freshness.discover import parse_catalog
from ca_freshness.download import DownloadError, download_official_file, download_verified, sha256_file
from ca_freshness.inventory import connect
from ca_freshness.job import InputFile, JobConfig, infer_role, main, run_job
from ca_freshness.llm import (
    LLMError,
    OpenAICompatibleClient,
    resolve_llm_config,
)
from ca_freshness.safety import (
    OFFICIAL_CATALOG_URL,
    PolicyError,
    UnsafePathError,
    assert_bulk_file_url,
    assert_catalog_page_url,
    assert_safe_output_path,
)
from ca_freshness.swarm import run_swarm

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).resolve().parent / "fixtures"
LLM_ENV_KEYS = (
    "OLLAMA_API_KEY",
    "OLLAMA_BASE_URL",
    "OLLAMA_MODEL",
    "CA_FRESHNESS_LLM_PROVIDER",
    "CA_FRESHNESS_LLM_BASE_URL",
    "CA_FRESHNESS_LLM_API_KEY_ENV",
    "CA_FRESHNESS_LLM_MODEL",
    "CA_FRESHNESS_LLM_ALLOW_PAID",
    "XAI_API_KEY",
    "XAI_MODEL",
    "XAI_BASE_URL",
)


class _IsolatedLlmEnv:
    def setUp(self) -> None:
        self._saved_llm_env = {key: os.environ.pop(key, None) for key in LLM_ENV_KEYS}

    def tearDown(self) -> None:
        for key in LLM_ENV_KEYS:
            os.environ.pop(key, None)
            saved = self._saved_llm_env.get(key)
            if saved is not None:
                os.environ[key] = saved


class CatalogTests(unittest.TestCase):
    def test_official_page_links_are_classified(self) -> None:
        catalog = parse_catalog(FIXTURES.joinpath("sco_catalog.html").read_text(encoding="utf-8"))
        self.assertEqual(catalog.page_url, OFFICIAL_CATALOG_URL)
        self.assertEqual(len(catalog.files), 5)
        roles = {item.url: item.role for item in catalog.files}
        self.assertEqual(roles["https://claimit.ca.gov/upd-property-records/00_All_Records.zip"], "all_records")
        self.assertEqual(
            roles["https://claimit.ca.gov/upd-property-records/04_From_500_To_Beyond.zip"],
            "value_band",
        )
        hosts = {item["host"] for item in catalog.rejected}
        self.assertIn("ucpi.sco.ca.gov", hosts)
        self.assertIn("claimit.ca.gov", hosts)
        self.assertTrue(all(not item.url.startswith("https://ucpi.sco.ca.gov") for item in catalog.files))

    def test_challenge_page_is_refused(self) -> None:
        html = "<html>Just a moment...<script src='https://challenges.cloudflare.com/x'></script></html>"
        with self.assertRaises(PolicyError):
            parse_catalog(html)

    def test_catalog_and_search_urls_are_limited(self) -> None:
        self.assertEqual(assert_catalog_page_url(OFFICIAL_CATALOG_URL), OFFICIAL_CATALOG_URL)
        with self.assertRaises(PolicyError):
            assert_catalog_page_url("https://ucpi.sco.ca.gov/en/Property/SearchIndex")
        with self.assertRaises(PolicyError):
            assert_catalog_page_url("https://claimit.ca.gov/")
        with self.assertRaises(PolicyError):
            assert_bulk_file_url("https://ucpi.sco.ca.gov/export.csv")
        with self.assertRaises(PolicyError):
            assert_bulk_file_url("https://claimit.ca.gov/app/search.csv")
        allowed = assert_bulk_file_url("https://claimit.ca.gov/upd-property-records/00_All_Records.zip")
        self.assertTrue(allowed.endswith(".zip"))


class PathTests(unittest.TestCase):
    def test_live_database_paths_are_refused(self) -> None:
        for raw in (
            "/var/lib/lostassets/inventory.sqlite",
            "/home/workspace/Archive/LostAssets/data.sqlite",
            "/home/lostassets/LostAssets/live.sqlite",
            "/home/quanta/QuantaCore/core.sqlite",
        ):
            with self.assertRaises(UnsafePathError):
                assert_safe_output_path(Path(raw))

    def test_symlink_into_a_live_tree_is_refused(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            link = Path(tmp) / "inventory.sqlite"
            link.symlink_to("/var/lib/lostassets/live.sqlite")
            with self.assertRaises(UnsafePathError):
                assert_safe_output_path(link)


class DownloadTests(unittest.TestCase):
    def test_blocked_url_does_not_call_the_transport(self) -> None:
        class Boom:
            def stream(self, *args, **kwargs):
                raise AssertionError("transport should not be called")

        with self.assertRaises(PolicyError):
            download_official_file("https://ucpi.sco.ca.gov/export.csv", Path("/tmp/ignored.csv"), transport=Boom())

    def test_resume_size_and_hash(self) -> None:
        payload = b"property-bytes-" + os.urandom(1200)

        class Transport:
            def __init__(self) -> None:
                self.calls = 0

            def stream(self, url, headers, timeout=60):
                self.calls += 1
                start = 0
                for key, value in headers.items():
                    if key.lower() == "range":
                        start = int(value.split("=")[1].split("-")[0])
                blob = payload[start:]
                status = 206 if start else 200
                if self.calls == 1:
                    sent = blob[:400]

                    def gen():
                        yield sent
                        raise ConnectionError("reset")

                    return status, {"content-length": str(len(sent))}, gen(), url
                headers_out = {
                    "content-range": f"bytes {start}-{len(payload) - 1}/{len(payload)}",
                    "content-length": str(len(blob)),
                    "etag": '"fixture"',
                }

                def gen_ok():
                    yield blob

                return status, headers_out, gen_ok(), url

        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "fixture.csv"
            transport = Transport()
            with self.assertRaises(DownloadError):
                download_verified("https://example.test/fixture.csv", dest, transport=transport)
            self.assertFalse(dest.exists())
            partial = Path(str(dest) + ".partial")
            self.assertGreater(partial.stat().st_size, 0)
            result = download_verified("https://example.test/fixture.csv", dest, transport=transport)
            self.assertEqual(result.size, len(payload))
            self.assertEqual(result.sha256, hashlib.sha256(payload).hexdigest())
            self.assertEqual(dest.read_bytes(), payload)
            self.assertFalse(partial.exists())
            self.assertEqual(result.status, "verified")

    def test_size_and_hash_mismatch(self) -> None:
        class Transport:
            def stream(self, url, headers, timeout=60):
                body = b"short-body"

                def gen():
                    yield body

                return 200, {"content-length": "999", "x-checksum-sha256": "abc"}, gen(), url

        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "bad.csv"
            with self.assertRaises(DownloadError) as caught:
                download_verified("https://example.test/bad.csv", dest, transport=Transport())
            self.assertIn("size mismatch", str(caught.exception))
            self.assertFalse(dest.exists())


class PipelineTests(_IsolatedLlmEnv, unittest.TestCase):

    def _config(self, tmp: Path, inputs: list[InputFile], **kwargs) -> JobConfig:
        database = tmp / "inventory.sqlite"
        return JobConfig(
            database_path=database,
            workspace_root=tmp,
            inputs=inputs,
            output_dir=tmp / "out",
            download_dir=tmp / "downloads",
            lite_heir_path=FIXTURES / "lite-heir.json",
            allow_network=False,
            swarm_client=kwargs.pop("swarm_client", None),
            notable_balance=kwargs.pop("notable_balance", 100.0),
            batch_size=kwargs.pop("batch_size", 2),
            workers=kwargs.pop("workers", 2),
            upsert_batch=kwargs.pop("upsert_batch", 2),
            **kwargs,
        )

    def _seed_case(self, database: Path) -> None:
        db = connect(database)
        db.execute(
            """
            INSERT INTO reclaim_iq_cases (case_id, owner_name, owner_state, privacy_authorized, agent_status)
            VALUES ('CASE-1', 'JANE DOE', 'CA', 0, 'Locked')
            """
        )
        db.execute(
            """
            INSERT INTO probate_underwriting_cases (underwriting_id, reclaim_case_id, state_code, status)
            VALUES ('UW-1', 'CASE-1', 'CA', 'Draft')
            """
        )
        db.execute(
            """
            INSERT INTO probate_score_history (
              underwriting_id, heir_confidence, estate_quality, timeline_score, exposure_score,
              composite_score, ltv_pct, pricing_band, model_version
            ) VALUES ('UW-1', 62, 70, 60, 55, 64, 20, 'Manual review', 'test')
            """
        )
        db.close()

    def test_upsert_changelog_and_swarm_report(self) -> None:
        import tempfile

        class MockSwarm:
            def __init__(self) -> None:
                self.calls = []

            def chat(self, messages, *, model):
                self.calls.append({"model": model, "messages": messages})
                payload = json.loads(messages[1]["content"])
                reviews = []
                for change in payload["changes"]:
                    if change.get("claimant_path") == "estate_heir" or change.get("case_id"):
                        reviews.append(
                            {
                                "property_id": change["property_id"],
                                "case_id": change.get("case_id") or "",
                                "needs_review": False,
                                "reason": "Dear owner, this should be discarded.",
                            }
                        )
                notable = []
                if payload["changes"]:
                    notable.append({"property_id": payload["changes"][0]["property_id"], "why": "Largest movement in the batch."})
                return json.dumps({"batch_summary": "Reviewed the batch.", "notable": notable, "heir_reviews": reviews})

        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            week1 = InputFile(FIXTURES / "week1_all_records.csv", "all_records", "week 1")
            first = run_job(self._config(tmp, [week1]))
            self.assertEqual(first.counts["new"], 4)
            self.assertEqual(first.swarm_status, "skipped_missing_key")
            self._seed_case(tmp / "inventory.sqlite")
            mock = MockSwarm()
            week2 = InputFile(FIXTURES / "week2_all_records.csv", "all_records", "week 2")
            second = run_job(self._config(tmp, [week2], swarm_client=mock))
            self.assertEqual(second.counts["new"], 1)
            self.assertEqual(second.counts["no_longer_listed"], 1)
            self.assertEqual(second.counts["balance_changed"], 1)
            self.assertEqual(second.counts["claim_counts_changed"], 2)
            self.assertGreaterEqual(len(mock.calls), 2)
            blob = json.dumps(mock.calls)
            self.assertNotIn("SECRETSTREET", blob)
            self.assertEqual(mock.calls[0]["model"], "deepseek-v4.1-flash")

            db = connect(tmp / "inventory.sqlite")
            removed = db.execute("SELECT listing_status FROM ca_properties WHERE property_id = '1002'").fetchone()
            self.assertEqual(removed["listing_status"], "no_longer_listed")
            kept = db.execute("SELECT current_cash_balance, number_of_pending_claims FROM ca_properties WHERE property_id = '1001'").fetchone()
            self.assertEqual(kept["current_cash_balance"], 400)
            self.assertEqual(kept["number_of_pending_claims"], 1)
            holder = db.execute("SELECT holder_name, owner_name FROM ca_properties WHERE property_id = '1004'").fetchone()
            self.assertEqual(holder["holder_name"], "WELLS, FARGO")
            self.assertEqual(holder["owner_name"], "LEE, CAROL")
            types = {row["change_type"] for row in db.execute("SELECT change_type FROM ca_change_log WHERE run_id = ?", (second.run_id,))}
            self.assertTrue({"new", "no_longer_listed", "balance_changed", "claim_counts_changed"} <= types)
            db.close()

            report = json.loads(second.report_json.read_text(encoding="utf-8"))
            self.assertEqual(report["swarm"]["provider"], "ollama")
            self.assertEqual(report["swarm"]["model"], "deepseek-v4.1-flash")
            self.assertFalse(report["safety"]["files_claims"])
            self.assertFalse(report["safety"]["contacts_owners"])
            self.assertFalse(report["safety"]["sends_outreach"])
            self.assertNotIn("SECRETSTREET", second.report_markdown.read_text(encoding="utf-8"))
            self.assertIn("does not file claims", second.report_markdown.read_text(encoding="utf-8"))
            flagged = {item["property_id"]: item for item in report["heir_reviews"]}
            self.assertIn("1001", flagged)
            self.assertTrue(flagged["1001"]["needs_review"])
            self.assertEqual(flagged["1001"]["case_id"], "CASE-1")
            self.assertEqual(flagged["1001"]["underwriting_id"], "UW-1")
            self.assertEqual(flagged["1001"]["claimant_path"], "estate_heir")
            self.assertEqual(flagged["1001"]["heir_confidence"], 62)
            self.assertNotIn("Dear owner", flagged["1001"]["reason"])
            self.assertIn("1005", flagged)
            self.assertIn("lite_heir_record", flagged["1005"]["match_sources"])
            log_text = second.change_log.read_text(encoding="utf-8")
            self.assertIn("no_longer_listed", log_text)
            manifest = json.loads(second.manifest_path.read_text(encoding="utf-8"))
            self.assertEqual(manifest["files"][0]["sha256"], sha256_file(FIXTURES / "week2_all_records.csv"))
            self.assertTrue((tmp / "out" / "reports" / "latest.json").is_file())

    def test_all_records_mode_does_not_upsert_a_value_band(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            result = run_job(
                self._config(
                    tmp,
                    [
                        InputFile(FIXTURES / "week1_all_records.csv", infer_role("week1_all_records.csv"), "all"),
                        InputFile(FIXTURES / "band_10_to_100.csv", infer_role("band_10_to_100.csv"), "band"),
                    ],
                    upsert_mode="all",
                )
            )
            self.assertEqual(result.counts["new"], 4)
            db = connect(tmp / "inventory.sqlite")
            missing = db.execute("SELECT property_id FROM ca_properties WHERE property_id = '9999'").fetchone()
            db.close()
            self.assertIsNone(missing)

    def test_zip_fixture_streams(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            archive_path = tmp / "00_All_Records.zip"
            with zipfile.ZipFile(archive_path, "w") as archive:
                archive.write(FIXTURES / "week1_all_records.csv", "All_Records__File_1_of_1.csv")
            result = run_job(self._config(tmp, [InputFile(archive_path, "all_records", "zip")]))
            self.assertEqual(result.counts["new"], 4)

    def test_shrink_does_not_delist(self) -> None:
        import tempfile

        from ca_freshness.safety import FreshnessError

        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            week1 = InputFile(FIXTURES / "week1_all_records.csv", "all_records", "week 1")
            run_job(self._config(tmp, [week1]))
            tiny = tmp / "tiny.csv"
            lines = FIXTURES.joinpath("week1_all_records.csv").read_text(encoding="utf-8").splitlines()
            tiny.write_text(lines[0] + "\n" + lines[1] + "\n", encoding="utf-8")
            with self.assertRaises(FreshnessError):
                run_job(self._config(tmp, [InputFile(tiny, "all_records", "tiny")]))
            db = connect(tmp / "inventory.sqlite")
            listed = db.execute("SELECT COUNT(*) AS n FROM ca_properties WHERE listing_status = 'listed'").fetchone()["n"]
            removed = db.execute("SELECT COUNT(*) AS n FROM ca_properties WHERE listing_status = 'no_longer_listed'").fetchone()["n"]
            db.close()
            self.assertEqual(listed, 4)
            self.assertEqual(removed, 0)

    def test_network_and_live_db_stay_closed(self) -> None:
        import tempfile

        from ca_freshness.safety import FreshnessError

        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            with self.assertRaises(FreshnessError):
                run_job(
                    JobConfig(
                        database_path=tmp / "inventory.sqlite",
                        workspace_root=tmp,
                        allow_network=False,
                        output_dir=tmp / "out",
                    )
                )
            with self.assertRaises(UnsafePathError):
                run_job(
                    JobConfig(
                        database_path=Path("/home/quanta/QuantaCore/live.sqlite"),
                        workspace_root=tmp,
                        inputs=[InputFile(FIXTURES / "week1_all_records.csv", "all_records", "week 1")],
                        output_dir=tmp / "out",
                        allow_network=False,
                    )
                )
            self.assertFalse(Path("/home/quanta/QuantaCore/live.sqlite").exists())

    def test_cli_uses_a_workspace_output_dir(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = Path(tmp_name)
            out_marker = ROOT / "out"
            existed = out_marker.exists()
            code = main(
                [
                    "--database",
                    str(tmp / "inventory.sqlite"),
                    "--output-dir",
                    str(tmp / "out"),
                    "--download-dir",
                    str(tmp / "downloads"),
                    "--input",
                    str(FIXTURES / "week1_all_records.csv"),
                ]
            )
            self.assertEqual(code, 0)
            self.assertTrue((tmp / "inventory.sqlite").is_file())
            self.assertTrue(list((tmp / "out" / "reports").glob("*/change-report.md")))
            if not existed:
                self.assertFalse(out_marker.exists())
            code = main(
                [
                    "--database",
                    "/var/lib/lostassets/inventory.sqlite",
                    "--output-dir",
                    str(tmp / "out2"),
                    "--input",
                    str(FIXTURES / "week1_all_records.csv"),
                ]
            )
            self.assertEqual(code, 2)
            self.assertFalse(Path("/var/lib/lostassets/inventory.sqlite").exists())


class SwarmClientTests(_IsolatedLlmEnv, unittest.TestCase):
    def test_default_provider_is_ollama_cloud(self) -> None:
        os.environ["XAI_API_KEY"] = "fake-xai-key-value"
        os.environ["XAI_MODEL"] = "grok-4-fast"
        os.environ["XAI_BASE_URL"] = "https://api.x.ai/v1"
        config = resolve_llm_config()
        self.assertEqual(config.provider, "ollama")
        self.assertEqual(config.base_url, "https://ollama.com/v1")
        self.assertEqual(config.model, "deepseek-v4.1-flash")
        self.assertEqual(config.api_key_env, "OLLAMA_API_KEY")
        self.assertFalse(config.allow_paid)

    def test_explicit_ollama_model_stays_on_ollama(self) -> None:
        os.environ["OLLAMA_MODEL"] = "deepseek-v4-pro:0813"
        config = resolve_llm_config()
        self.assertEqual(config.provider, "ollama")
        self.assertEqual(config.base_url, "https://ollama.com/v1")
        self.assertEqual(config.model, "deepseek-v4-pro:0813")
        os.environ["OLLAMA_MODEL"] = "deepseek-v4.1-flash:1017"
        self.assertEqual(resolve_llm_config().model, "deepseek-v4.1-flash:1017")

    def test_paid_provider_is_refused_without_explicit_settings(self) -> None:
        os.environ["CA_FRESHNESS_LLM_PROVIDER"] = "xai"
        os.environ["CA_FRESHNESS_LLM_BASE_URL"] = "https://api.x.ai/v1"
        os.environ["CA_FRESHNESS_LLM_API_KEY_ENV"] = "XAI_API_KEY"
        os.environ["CA_FRESHNESS_LLM_MODEL"] = "grok-4-fast"
        os.environ["XAI_API_KEY"] = "fake-xai-key-value"
        with self.assertRaises(LLMError) as caught:
            resolve_llm_config()
        self.assertIn("No fallback is applied.", str(caught.exception))
        self.assertNotIn("fake-xai-key-value", str(caught.exception))
        os.environ["CA_FRESHNESS_LLM_ALLOW_PAID"] = "1"
        config = resolve_llm_config()
        self.assertEqual(config.provider, "xai")
        self.assertEqual(config.base_url, "https://api.x.ai/v1")
        self.assertEqual(config.api_key_env, "XAI_API_KEY")
        self.assertTrue(config.allow_paid)

    def test_explicit_provider_is_used_only_when_fully_configured(self) -> None:
        os.environ["CA_FRESHNESS_LLM_PROVIDER"] = "local"
        os.environ["CA_FRESHNESS_LLM_BASE_URL"] = "https://llm.example.test/v1"
        with self.assertRaises(LLMError) as incomplete:
            resolve_llm_config()
        self.assertIn("No fallback is applied.", str(incomplete.exception))
        os.environ["CA_FRESHNESS_LLM_API_KEY_ENV"] = "LOCAL_LLM_KEY"
        os.environ["CA_FRESHNESS_LLM_MODEL"] = "some-model"
        config = resolve_llm_config()
        self.assertEqual(config.provider, "local")
        self.assertEqual(config.base_url, "https://llm.example.test/v1")
        self.assertEqual(config.api_key_env, "LOCAL_LLM_KEY")
        self.assertEqual(config.model, "some-model")
        self.assertFalse(config.allow_paid)

    def test_ollama_base_url_cannot_point_at_a_paid_host(self) -> None:
        os.environ["OLLAMA_BASE_URL"] = "https://api.openai.com/v1"
        with self.assertRaises(LLMError) as caught:
            resolve_llm_config()
        self.assertIn("No fallback is applied.", str(caught.exception))

    def test_openai_compatible_request_and_redaction(self) -> None:
        captured = {}

        class Response:
            def read(self):
                return json.dumps({"choices": [{"message": {"content": '{"batch_summary":"ok","notable":[],"heir_reviews":[]}'}}]}).encode()

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def opener(request, timeout):
            captured["url"] = request.full_url
            captured["body"] = json.loads(request.data.decode())
            captured["has_auth"] = request.get_header("Authorization", "").startswith("Bearer ")
            return Response()

        client = OpenAICompatibleClient(api_key="unit-test-secret-value", opener=opener)
        text = client.chat([{"role": "user", "content": "hi"}], model="deepseek-v4.1-flash")
        self.assertIn("ok", text)
        self.assertEqual(captured["url"], "https://ollama.com/v1/chat/completions")
        self.assertEqual(captured["body"]["model"], "deepseek-v4.1-flash")
        self.assertTrue(captured["has_auth"])
        self.assertNotIn("unit-test-secret-value", text)

        def bad(request, timeout):
            raise HTTPError(request.full_url, 401, "denied", None, io.BytesIO(b"key unit-test-secret-value"))

        with self.assertRaises(LLMError) as caught:
            OpenAICompatibleClient(api_key="unit-test-secret-value", opener=bad).chat(
                [{"role": "user", "content": "hi"}],
                model="deepseek-v4.1-flash",
            )
        self.assertNotIn("unit-test-secret-value", str(caught.exception))
        self.assertIn("[redacted]", str(caught.exception))
        self.assertIn("status=401", str(caught.exception))

        def unused(request, timeout):
            raise AssertionError("paid host must not be called")

        with self.assertRaises(LLMError):
            OpenAICompatibleClient(
                api_key="unit-test-secret-value",
                base_url="https://api.x.ai/v1",
                opener=unused,
            )

    def test_batches_fan_out(self) -> None:
        class Mock:
            def __init__(self) -> None:
                self.n = 0

            def chat(self, messages, *, model):
                self.n += 1
                payload = json.loads(messages[1]["content"])
                return json.dumps(
                    {
                        "batch_summary": f"batch {self.n}",
                        "notable": [],
                        "heir_reviews": [
                            {
                                "property_id": payload["changes"][0]["property_id"],
                                "case_id": None,
                                "needs_review": True,
                                "reason": "Review only.",
                            }
                        ],
                    }
                )

        items = [{"property_id": str(i), "change_types": ["new"], "new_balance": i, "previous_balance": 0} for i in range(5)]
        mock = Mock()
        outcome = run_swarm(items, mock, model="deepseek-v4.1-flash", batch_size=2, workers=3)
        self.assertEqual(outcome.batches, 3)
        self.assertEqual(mock.n, 3)
        self.assertEqual(outcome.status, "completed")
        self.assertEqual(len(outcome.heir_reviews), 3)

    def test_package_has_no_search_or_outreach_client(self) -> None:
        text = "\n".join(path.read_text(encoding="utf-8") for path in (ROOT / "ca_freshness").glob("*.py"))
        self.assertNotIn("SearchIndex", text)
        self.assertNotIn("smtp", text.lower())
        self.assertNotIn("claimit.ca.gov/app", text)
        self.assertNotIn("XAI_API_KEY", text)
        self.assertNotIn("api.x.ai", text)
        self.assertNotIn("grok-4", text)


if __name__ == "__main__":
    unittest.main()
