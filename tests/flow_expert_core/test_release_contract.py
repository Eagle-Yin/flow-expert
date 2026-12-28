import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from tools.release import build_release, release_inheritance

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


def _make_inheritance_repo(root: Path) -> Path:
    """Release-contract fixture with one generated mirror ownership rule."""
    repo = _make_repo(root)
    subprocess.run(["git", "-C", str(repo), "config", "core.autocrlf", "false"], check=True)
    (repo / "tools" / "release").mkdir(parents=True, exist_ok=True)
    (repo / "tools" / "release" / "embedded_inheritance.json").write_text(json.dumps({
        "schema": release_inheritance.MANIFEST_SCHEMA,
        "generated_mirrors": [{
            "source": "flow_expert_core",
            "mirror": "plugins/dsh-flow-expert/_mirror",
        }],
    }, indent=2) + "\n", encoding="utf-8", newline="\n")
    mirror = repo / "plugins" / "dsh-flow-expert" / "_mirror"
    for source in sorted((repo / "flow_expert_core").rglob("*")):
        if not source.is_file():
            continue
        target = mirror / source.relative_to(repo / "flow_expert_core")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(source.read_bytes())
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "register generated mirror"], check=True)
    return repo


def _rewrite_zip(source: Path, target: Path, mutate) -> None:
    with zipfile.ZipFile(source) as zin:
        entries = {name: zin.read(name) for name in zin.namelist()}
    mutate(entries)
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zout:
        for name, data in entries.items():
            zout.writestr(name, data)


class ReleaseInheritanceTests(unittest.TestCase):
    def test_r0_detects_drift_missing_and_unregistered_copies_then_sync_repairs(self):
        with tempfile.TemporaryDirectory(prefix="fe-inherit-r0-") as td:
            repo = _make_inheritance_repo(Path(td) / "repo")
            inventory = [p.relative_to(repo).as_posix() for p in build_release._runtime_source_paths(repo)]
            self.assertEqual(release_inheritance.check_inheritance(repo, inventory), [])
            mirror = repo / "plugins" / "dsh-flow-expert" / "_mirror"
            (mirror / "cli.py").write_text("tampered\n", encoding="utf-8")
            (mirror / "cli.py").exists()
            (mirror / "__init__.py").unlink()
            (mirror / "stale.py").write_text("stale\n", encoding="utf-8")
            rogue = repo / "vendor" / "pelint-flow-legacy" / "flow_expert_core" / "rogue.py"
            rogue.parent.mkdir(parents=True, exist_ok=True)
            rogue.write_text("rogue\n", encoding="utf-8")
            inventory = [p.relative_to(repo).as_posix() for p in build_release._runtime_source_paths(repo)]
            issues = release_inheritance.check_inheritance(repo, inventory)
            for expected in (
                "mirror_drift:plugins/dsh-flow-expert/_mirror/cli.py",
                "mirror_missing:plugins/dsh-flow-expert/_mirror/__init__.py",
                "mirror_unregistered_file:plugins/dsh-flow-expert/_mirror/stale.py",
                "unregistered_embedded_copy:vendor/pelint-flow-legacy/flow_expert_core/rogue.py",
            ):
                self.assertIn(expected, issues)
            report = release_inheritance.sync_mirrors(repo, inventory)
            self.assertIn("plugins/dsh-flow-expert/_mirror/cli.py", report["written"])
            self.assertIn("plugins/dsh-flow-expert/_mirror/__init__.py", report["written"])
            self.assertIn("plugins/dsh-flow-expert/_mirror/stale.py", report["removed"])
            self.assertEqual((mirror / "cli.py").read_bytes(), (repo / "flow_expert_core" / "cli.py").read_bytes())
            self.assertEqual(release_inheritance.check_inheritance(repo, inventory),
                             ["unregistered_embedded_copy:vendor/pelint-flow-legacy/flow_expert_core/rogue.py"])
            rogue.unlink()
            inventory = [p.relative_to(repo).as_posix() for p in build_release._runtime_source_paths(repo)]
            self.assertEqual(release_inheritance.check_inheritance(repo, inventory), [])

    def test_r0_real_portable_runtime_without_manifest_fails_closed(self):
        with tempfile.TemporaryDirectory(prefix="fe-inherit-missing-") as td:
            repo = _make_repo(Path(td) / "repo")
            for rel in ("flow_expert_core/entry_service.py",
                        "plugins/flow-expert-agent-plugin/flow_expert_core/entry_service.py"):
                p = repo / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("STUB = True\n", encoding="utf-8")
            with self.assertRaisesRegex(release_inheritance.InheritanceError, "ownership manifest missing"):
                release_inheritance.load_manifest(repo)
            issues = release_inheritance.check_inheritance(repo, ["flow_expert_core/entry_service.py"])
            self.assertTrue(any("ownership manifest missing" in issue for issue in issues))

    def test_r1_build_ids_bind_content_and_dirty_builder_is_never_publishable(self):
        with tempfile.TemporaryDirectory(prefix="fe-inherit-r1-") as td:
            repo = _make_inheritance_repo(Path(td) / "repo")
            # Local --allow-dirty with an uncommitted recipe edit must be blocked
            # from publication even when runtime sources are unchanged.
            builder = repo / "tools" / "release" / "build_release.py"
            builder.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / "tools" / "release" / "build_release.py", builder)
            (repo / "tools" / "release" / "release_inheritance.py").write_bytes(
                (ROOT / "tools" / "release" / "release_inheritance.py").read_bytes()
            )
            dirty = build_release.build_release(repo, Path(td) / "dirty-out", allow_dirty=True)
            self.assertFalse(dirty["publishable"])
            self.assertTrue(dirty["release_id"].endswith("-dirty"))
            build_release.verify_artifact_manifest(Path(dirty["artifact_manifest"]))
            # Make a clean commit, then two local builds must be identical.
            subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "builder"], check=True)
            m1 = build_release.build_release(repo, Path(td) / "out1")
            m2 = build_release.build_release(repo, Path(td) / "out2")
            self.assertTrue(m1["publishable"] is False)  # still missing LICENSE in fixture
            self.assertEqual(m1["build_id"], m2["build_id"])
            self.assertEqual(m1["archive_sha256"], m2["archive_sha256"])
            self.assertEqual(Path(m1["archive"]).read_bytes(), Path(m2["archive"]).read_bytes())
            self.assertEqual(build_release.verify_artifact_manifest(Path(m1["artifact_manifest"])), [])
            with zipfile.ZipFile(m1["archive"]) as zf:
                names = set(zf.namelist())
            self.assertIn("plugins/dsh-flow-expert/_mirror/cli.py", names)
            self.assertIn("plugins/dsh-flow-expert/_mirror/__init__.py", names)
            # R1 immutability: same identity cannot be overwritten in-place.
            with self.assertRaisesRegex(build_release.ReleaseBuildError, "immutable release directory already exists"):
                build_release.build_release(repo, Path(td) / "out1")
            # A one-byte ZIP content change must be detected by recomputing
            # every recorded runtime hash, not by trusting the manifest.
            changed_copy = Path(td) / "changed-cli.zip"
            def mutate_cli(entries):
                entries["flow_expert_core/cli.py"] += b"# mutate artifact copy\n"
            _rewrite_zip(Path(m1["archive"]), changed_copy, mutate_cli)
            issues = build_release.verify_artifact_manifest(Path(m1["artifact_manifest"]), changed_copy)
            self.assertIn("runtime_file_sha256_mismatch:flow_expert_core/cli.py", issues)
            self.assertIn("runtime_tree_hash_recompute_mismatch", issues)
            # Changing the recipe changes build_id even with identical runtime bytes.
            manifest = repo / "tools" / "release" / "embedded_inheritance.json"
            data = json.loads(manifest.read_text(encoding="utf-8"))
            data["generated_mirrors"][0]["mirror"] = "plugins/dsh-flow-expert/_mirror"
            data["note"] = "recipe change"
            manifest.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")
            subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "recipe change"], check=True)
            m3 = build_release.build_release(repo, Path(td) / "out3")
            self.assertNotEqual(m1["build_id"], m3["build_id"])
            self.assertEqual(m1["source_tree_hash"], m3["source_tree_hash"])
            self.assertNotEqual(m1["archive_sha256"], m3["archive_sha256"])
            # Old evidence cannot validate the new artifact or vice versa.
            old_vs_new = build_release.verify_artifact_manifest(Path(m1["artifact_manifest"]), Path(m3["archive"]))
            self.assertTrue(old_vs_new)
            self.assertTrue(any("archive_bytes_mismatch" in s or "archive_sha256_mismatch" in s for s in old_vs_new))
            self.assertIn("identity_mismatch:build_id", old_vs_new)

    def test_r1_verifier_detects_tampered_or_incomplete_archives(self):
        with tempfile.TemporaryDirectory(prefix="fe-inherit-tamper-") as td:
            repo = _make_inheritance_repo(Path(td) / "repo")
            built = build_release.build_release(repo, Path(td) / "out")
            archive = Path(built["archive"])
            manifest = Path(built["artifact_manifest"])
            work = Path(td) / "tamper"
            work.mkdir()
            appended = work / "appended.zip"
            appended.write_bytes(archive.read_bytes() + b"tamper")
            issues = build_release.verify_artifact_manifest(manifest, appended)
            self.assertIn("archive_bytes_mismatch", issues)
            self.assertIn("archive_sha256_mismatch", issues)
            extra = work / "extra.zip"
            _rewrite_zip(archive, extra, lambda e: e.__setitem__("injected.txt", b"unregistered"))
            issues = build_release.verify_artifact_manifest(manifest, extra)
            self.assertIn("archive_sha256_mismatch", issues)
            self.assertIn("archive_runtime_file_unregistered:injected.txt", issues)
            missing = work / "missing.zip"
            _rewrite_zip(archive, missing, lambda e: e.pop("flow_expert_core/cli.py"))
            issues = build_release.verify_artifact_manifest(manifest, missing)
            self.assertIn("archive_runtime_file_missing:flow_expert_core/cli.py", issues)
            changed = work / "changed.zip"
            def mutate_embedded(entries):
                embedded = json.loads(entries["release.json"].decode("utf-8"))
                embedded["git_commit"] = "0" * 40
                entries["release.json"] = json.dumps(embedded).encode("utf-8")
            _rewrite_zip(archive, changed, mutate_embedded)
            issues = build_release.verify_artifact_manifest(manifest, changed)
            self.assertIn("embedded_release_json_sha256_mismatch", issues)
            self.assertIn("identity_mismatch:git_commit", issues)


if __name__ == "__main__":
    unittest.main()
