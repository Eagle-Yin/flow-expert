import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tools.release import build_release

ROOT = Path(__file__).resolve().parents[2]
INSTALLER = ROOT / "deploy" / "install_flow_expert.py"
STUB_CLI = "import json\nprint(json.dumps({'ok': True, 'version': '0.2.1'}))\n"


def _make_repo(root: Path) -> Path:
    files = {
        "flow_expert_core/__init__.py": "",
        "flow_expert_core/cli.py": STUB_CLI,
        "flow_expert_core/standards/index.json": '{"schema":"flow-expert.standards-index/2.0","entries":[],"external_assets":[]}\n',
        "vendor/pelint-flow/runtime.txt": "layout\n",
        "vendor/pelint-flow-legacy/runtime.txt": "legacy\n",
        "plugins/dsh-flow-expert/package.json": '{"name":"@local/dsh-flow-expert","version":"0.2.1"}\n',
        "deploy/release_contract.py": (ROOT / "deploy" / "release_contract.py").read_text(encoding="utf-8"),
        "research/round17/readiness_baseline_manifest.json": '{"schema":"baseline/1.0"}\n',
        "research/flow2/closure/flow2_model_closed.json": "{}\n",
        "research/flow2/flow2_model.json": "{}\n",
        "tests/flow_expert_core/fixtures/standard_manifest.json": '{"assets":[]}\n',
        "deliverables/flow-expert-development-20261218/02_功能规则配置设计_测试通过标准二.json": "{}\n",
        "mvp_flow/online_collab/online-final-20261218/chart/rev_02/sample.txt": "probe\n",
        "README.md": "# fixture\n",
        "tests/should_not_ship.py": "raise SystemExit(1)\n",
        "research/history/should_not_ship.json": "{}\n",
    }
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8", newline="\n")
    subprocess.run(["git", "-C", str(root), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.email", "release-test@example.invalid"], check=True)
    subprocess.run(["git", "-C", str(root), "config", "user.name", "release-test"], check=True)
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-q", "-m", "fixture"], check=True)
    return root


def _install_env(hermes_home: Path) -> dict:
    (hermes_home / "skills").mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    env["HERMES_HOME"] = str(hermes_home)
    env.pop("PYTHONPATH", None)
    return env


def _run_installer(pkg: Path, prefix: Path, hermes_home: Path):
    cp = subprocess.run(
        [sys.executable, "-B", str(INSTALLER), "--target", "hermes", "--package", str(pkg), "--prefix", str(prefix)],
        capture_output=True, text=True, encoding="utf-8", errors="replace", env=_install_env(hermes_home), timeout=60,
    )
    return cp


class ReleaseBuildTests(unittest.TestCase):
    def test_deterministic_runtime_build_and_dirty_gate(self):
        with tempfile.TemporaryDirectory(prefix="fe-release-") as td:
            root = _make_repo(Path(td) / "repo")
            m1 = build_release.build_release(root, Path(td) / "out1")
            m2 = build_release.build_release(root, Path(td) / "out2")
            self.assertEqual(m1["release_id"], m2["release_id"])
            self.assertEqual(m1["source_tree_hash"], m2["source_tree_hash"])
            self.assertEqual(m1["runtime_files_count"], 8)
            self.assertFalse(m1["publishable"])
            self.assertIn("LICENSE missing at repository root", m1["publication_blockers"])
            self.assertEqual(Path(m1["archive"]).read_bytes(), Path(m2["archive"]).read_bytes())
            paths = {e["path"] for e in json.loads(Path(m1["runtime_dir"]).joinpath("release.json").read_text(encoding="utf-8"))["files"]}
            self.assertFalse(any((p.startswith("tests/") and p.endswith(".py"))
                                 or "should_not_ship" in p for p in paths))
            self.assertIn("flow_expert_core/standards/index.json", paths)
            self.assertIn("README.md", paths)
            for forbidden in (
                "research/round17/readiness_baseline_manifest.json",
                "research/flow2/closure/flow2_model_closed.json",
                "research/flow2/flow2_model.json",
                "tests/flow_expert_core/fixtures/standard_manifest.json",
                "deliverables/flow-expert-development-20261218/02_功能规则配置设计_测试通过标准二.json",
                "mvp_flow/online_collab/online-final-20261218/chart/rev_02/sample.txt",
            ):
                self.assertNotIn(forbidden, paths)
            (root / "flow_expert_core" / "cli.py").write_text(STUB_CLI + "# dirty\n", encoding="utf-8")
            with self.assertRaises(build_release.ReleaseBuildError):
                build_release.build_release(root, Path(td) / "out3")


class RuntimeHygieneTests(unittest.TestCase):
    def test_exclusion_list_matches_audit_and_keeps_formal_entry_points(self):
        from flow_expert_core import architecture_audit as aa

        inv = aa.audit_open_platform(ROOT)["inventory"]
        unreferenced = set(inv["unreferenced_core_modules"])
        self.assertEqual(build_release.EXCLUDED_UNREFERENCED_MODULES, unreferenced)
        shipped = {p.relative_to(ROOT).as_posix() for p in build_release._runtime_source_paths(ROOT)}
        for name in unreferenced:
            rel = "flow_expert_core/" + name.replace(".", "/") + ".py"
            self.assertNotIn(rel, shipped, f"unreferenced legacy module leaked into runtime: {rel}")
        for required in ("flow_expert_core/cli.py", "flow_expert_core/mcp_server.py",
                         "flow_expert_core/entry_service.py", "flow_expert_core/quality_guard.py",
                         "flow_expert_core/invariants.py", "flow_expert_core/role_ops.py",
                         "flow_expert_core/document_platforms/__init__.py",
                         "flow_expert_core/document_platforms/feishu.py"):
            self.assertIn(required, shipped, f"required runtime module missing: {required}")
        self.assertIn("README.md", shipped)
        self.assertIn("flow_expert_core/standards/index.json", shipped)
        for forbidden in (
            "research/round17/readiness_baseline_manifest.json",
            "research/flow2/closure/flow2_model_closed.json",
            "research/flow2/flow2_model.json",
            "tests/flow_expert_core/fixtures/standard_manifest.json",
            "deliverables/flow-expert-development-20261218/02_功能规则配置设计_测试通过标准二.json",
        ):
            self.assertNotIn(forbidden, shipped, f"historical/release-history asset leaked into runtime: {forbidden}")
        for prefix in ("research/", "deliverables/", "mvp_flow/", "tests/"):
            self.assertFalse(any(p.startswith(prefix) for p in shipped),
                             f"non-runtime source prefix leaked into runtime inventory: {prefix}")
        # Negative control: the predicate accepts only listed core modules.
        self.assertTrue(build_release._is_excluded_legacy_module(Path("flow_expert_core/draft_gate.py")))
        self.assertFalse(build_release._is_excluded_legacy_module(Path("flow_expert_core/cli.py")))
        self.assertFalse(build_release._is_excluded_legacy_module(Path("deploy/draft_gate.py")))

    def test_release_closure_includes_diagram_dependencies_and_imports_in_isolation(self):
        from flow_expert_core import architecture_audit as aa

        mods, imports = aa._runtime_module_graph(ROOT / "flow_expert_core")
        self.assertIn("flow_engine_fork", mods)
        active = aa._runtime_closure(imports, aa.RUNTIME_ENTRY_MODULES)
        for name in ("diagram_service", "flow_engine_fork", "flow_engine8",
                     "flow_engine_alt", "flow_engine"):
            self.assertIn(name, active)
        with tempfile.TemporaryDirectory() as td:
            meta = build_release.build_release(ROOT, Path(td) / "out", allow_dirty=True)
            runtime_dir = Path(meta["runtime_dir"])
            code = (
                "from flow_expert_core import diagram_service, flow_engine_fork, flow_engine8\n"
                "from flow_expert_core.diagram_service import engine_info\n"
                "print(engine_info()['version'])\n"
            )
            env = {k: v for k, v in os.environ.items() if k.upper() in ("SYSTEMROOT", "WINDIR", "PATH", "TEMP", "TMP")}
            env["PYTHONPATH"] = str(runtime_dir)
            env["PYTHONUTF8"] = "1"
            proc = subprocess.run(
                [sys.executable, "-B", "-c", code],
                cwd=str(Path(td)), env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            self.assertTrue(proc.stdout.strip(), proc.stdout + proc.stderr)


class TransactionalInstallerTests(unittest.TestCase):
    def _fixture(self, td: Path):
        repo = _make_repo(td / "repo")
        meta = build_release.build_release(repo, td / "out")
        return meta, Path(meta["runtime_dir"])

    def test_tampered_package_is_rejected_before_prefix_exists(self):
        with tempfile.TemporaryDirectory(prefix="fe-install-") as td:
            td = Path(td)
            _, runtime = self._fixture(td)
            tampered = td / "tampered"
            shutil.copytree(runtime, tampered)
            p = tampered / "flow_expert_core" / "cli.py"
            p.write_text(p.read_text(encoding="utf-8") + "\n# tampered\n", encoding="utf-8")
            prefix = td / "prefix"
            cp = _run_installer(tampered, prefix, td / "hermes")
            self.assertEqual(cp.returncode, 2, cp.stdout + cp.stderr)
            self.assertIn("release verification failed", cp.stdout)
            self.assertFalse(prefix.exists())

    def test_dsh_activation_in_isolated_profile(self):
        with tempfile.TemporaryDirectory(prefix="fe-dsh-") as td:
            td = Path(td)
            _, runtime = self._fixture(td)
            prefix = td / "prefix"
            profile = td / "profile"
            profile.mkdir()
            (profile / "package.json").write_text('{"name":"fixture-profile","dependencies":{}}\n', encoding="utf-8")
            env = _install_env(td / "hermes")
            cp = subprocess.run(
                [sys.executable, "-B", str(INSTALLER), "--target", "dsh", "--package", str(runtime),
                 "--prefix", str(prefix), "--dsh-profile", str(profile)],
                capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, timeout=60,
            )
            self.assertEqual(cp.returncode, 0, cp.stdout + cp.stderr)
            link = profile / "node_modules" / "@local" / "dsh-flow-expert"
            self.assertFalse(link.exists(), "installer must not create DSH host profile links")
            deps = json.loads((profile / "package.json").read_text(encoding="utf-8"))["dependencies"]
            self.assertEqual(deps, {}, "installer must not modify DSH host profile package.json")
            self.assertIn("skipped_host_untouched", cp.stdout)
            self.assertIn("HOST_INTEGRATION_GUIDE target=dsh", cp.stdout)
            receipt = json.loads((prefix / "install_receipt.json").read_text(encoding="utf-8"))
            self.assertEqual(receipt["target"], "dsh")
            self.assertEqual(receipt["files_verified"], 8)
            self.assertFalse(receipt["host_modified"])

    def test_upgrade_is_clean_swap_and_retains_previous(self):
        with tempfile.TemporaryDirectory(prefix="fe-upgrade-") as td:
            td = Path(td)
            _, runtime = self._fixture(td)
            pkg1 = td / "pkg1"
            shutil.copytree(runtime, pkg1)
            meta1 = json.loads((pkg1 / "release.json").read_text(encoding="utf-8"))
            probe = pkg1 / "flow_expert_core" / "_stale_probe.txt"
            probe.write_text("old-only\n", encoding="utf-8")
            meta1["release_id"] = "flow-expert-test-v1-stale"
            data = probe.read_bytes()
            meta1["files"].append({"path": "flow_expert_core/_stale_probe.txt", "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()})
            (pkg1 / "release.json").write_text(json.dumps(meta1, ensure_ascii=False, indent=2), encoding="utf-8")
            prefix = td / "prefix"
            cp1 = _run_installer(pkg1, prefix, td / "hermes")
            self.assertEqual(cp1.returncode, 0, cp1.stdout + cp1.stderr)
            self.assertTrue((prefix / "flow_expert_core" / "_stale_probe.txt").is_file())
            cp2 = _run_installer(runtime, prefix, td / "hermes")
            self.assertEqual(cp2.returncode, 0, cp2.stdout + cp2.stderr)
            self.assertFalse((prefix / "flow_expert_core" / "_stale_probe.txt").exists())
            self.assertTrue((prefix.parent / (prefix.name + ".previous") / "flow_expert_core" / "_stale_probe.txt").is_file())
            receipt = json.loads((prefix / "install_receipt.json").read_text(encoding="utf-8"))
            self.assertEqual(receipt["files_verified"], 8)
            self.assertEqual(receipt["release_id"], json.loads((runtime / "release.json").read_text(encoding="utf-8"))["release_id"])
            self.assertFalse((td / "hermes" / "skills" / "flow-expert" / "SKILL.md").exists(),
                             "installer must not modify Hermes host skill directories")
            self.assertTrue((prefix / "skills" / "flow-expert" / "SKILL.md").is_file())
            self.assertFalse(receipt["host_modified"])

    def test_installed_wrapper_pins_runtime_directory(self):
        with tempfile.TemporaryDirectory(prefix="fe-wrapper-pin-") as td:
            td = Path(td)
            _, runtime = self._fixture(td)
            prefix = td / "prefix"
            cp = _run_installer(runtime, prefix, td / "hermes")
            self.assertEqual(cp.returncode, 0, cp.stdout + cp.stderr)
            env = _install_env(td / "hermes")
            if os.name == "nt":
                wrapper = prefix / "bin" / "flow-expert.cmd"
                argv = ["cmd.exe", "/c", str(wrapper), "status"]
            else:
                wrapper = prefix / "bin" / "flow-expert"
                argv = [str(wrapper), "status"]
            # Deliberately launch from the developer checkout. The wrapper must
            # use the installed copy's stub, not the checkout's real CLI module.
            run = subprocess.run(argv, cwd=str(ROOT), capture_output=True, text=True,
                                 encoding="utf-8", errors="replace", env=env, timeout=30)
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            self.assertEqual(json.loads(run.stdout.strip()), {"ok": True, "version": "0.2.1"})

    def test_failure_after_swap_rolls_back_existing_prefix(self):
        from deploy import install_flow_expert as inst
        with tempfile.TemporaryDirectory(prefix="fe-rollback-") as td:
            td = Path(td)
            _, runtime = self._fixture(td)
            prefix = td / "prefix"
            cp1 = _run_installer(runtime, prefix, td / "hermes")
            self.assertEqual(cp1.returncode, 0, cp1.stdout + cp1.stderr)
            old_release = json.loads((prefix / "install_receipt.json").read_text(encoding="utf-8"))["release_id"]
            pkg2 = td / "pkg2"
            shutil.copytree(runtime, pkg2)
            meta2 = json.loads((pkg2 / "release.json").read_text(encoding="utf-8"))
            meta2["release_id"] = "flow-expert-test-v2-rollback"
            (pkg2 / "release.json").write_text(json.dumps(meta2, ensure_ascii=False, indent=2), encoding="utf-8")
            env = _install_env(td / "hermes")
            old_env = os.environ.get("HERMES_HOME")
            os.environ["HERMES_HOME"] = env["HERMES_HOME"]
            try:
                argv = [str(INSTALLER), "--target", "hermes", "--package", str(pkg2), "--prefix", str(prefix)]
                with mock.patch.object(sys, "argv", argv), mock.patch.object(
                    inst, "_verify_cli", side_effect=[None, inst.InstallTransactionError("injected final verification failure")]
                ):
                    rc = inst.main()
            finally:
                if old_env is None:
                    os.environ.pop("HERMES_HOME", None)
                else:
                    os.environ["HERMES_HOME"] = old_env
            self.assertEqual(rc, 2)
            self.assertEqual(json.loads((prefix / "install_receipt.json").read_text(encoding="utf-8"))["release_id"], old_release)
            self.assertFalse((prefix.parent / (prefix.name + ".staging-" + str(os.getpid()))).exists())


if __name__ == "__main__":
    unittest.main()
