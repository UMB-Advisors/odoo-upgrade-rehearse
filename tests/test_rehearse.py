# SPDX-License-Identifier: AGPL-3.0-or-later
"""bin/odoo-upgrade-rehearse argument and gate-file handling, against a docker stub (no daemon is touched).

What must hold, or a PASS means nothing:
- the gate file is parsed, never sourced, and is fail closed (unknown or duplicate key, malformed value, missing
  file, a neutralize SQL without its check: exit 2 before docker);
- its neutralize SQL and check SQL run at EVERY neutralization, after the tool's own;
- the verifier reads the gate's access TSVs and signer, and nothing else;
- a named hook is mandatory and fail closed, and a run whose named hook stage never ran FAILs;
- a source image that is not a dated build (or not the gate's pin) makes the run a control, not a gate.
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REHEARSE = os.path.join(REPO, "bin", "odoo-upgrade-rehearse")
HOOKS = os.path.join(REPO, "bin", "hooks.sh")
sys.path.insert(0, os.path.join(REPO, "tools"))
SRC = "odoo:19.0-20260101"


def text_of(path):
    with open(path) as f:
        return f.read()


def function(name):
    m = re.search(r"(?ms)^" + name + r"\(\) \{.*?^\}\n", text_of(REHEARSE))
    assert m, name
    return m.group(0)


class Case(unittest.TestCase):
    def setUp(self):
        self.t = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.t)
        os.makedirs(os.path.join(self.t, "bin"))
        os.makedirs(os.path.join(self.t, "gate"))
        with open(os.path.join(self.t, "bin", "docker"), "w") as f:  # refuses every call: the run stops at the network
            f.write("#!/usr/bin/env bash\necho \"$*\" >> \"$STUB_LOG\"\nexit 1\n")
        os.chmod(os.path.join(self.t, "bin", "docker"), 0o755)
        for name in ("d.dump", "f.tgz"):
            open(os.path.join(self.t, name), "w").close()
        self.log = os.path.join(self.t, "docker.log")
        open(self.log, "w").close()
        self.env = {"PATH": os.path.join(self.t, "bin") + ":" + os.environ["PATH"], "HOME": self.t, "STUB_LOG": self.log}
        self.files = {}
        for key, body in (("neutralize_sql", "UPDATE x SET y = NULL;\n"), ("neutralize_check_sql", "SELECT 1;\n"),
                          ("hook", "hook() { return 0; }\n"), ("narrowings", "# none\n"), ("widenings", "# none\n"),
                          ("pre1", "SELECT 1;\n"), ("pre2", "SELECT 2;\n")):
            self.files[key] = self.put("gate/" + key, body)

    def put(self, rel, body):
        path = os.path.join(self.t, rel)
        with open(path, "w") as f:
            f.write(body)
        return path

    def gate(self, drop=(), **over):
        kv = {k: self.files[k] for k in ("neutralize_sql", "neutralize_check_sql", "hook", "narrowings", "widenings")}
        kv.update(over)
        lines = ["# synthetic gate file"] + [f"{k}={v}" for k, v in kv.items() if k not in drop]
        return self.put("gate/gate.conf", "\n".join(lines) + "\n")

    def rehearse(self, *args, src=SRC):
        p = subprocess.run([REHEARSE, "--label", "rt", "--dump", self.t + "/d.dump", "--filestore", self.t + "/f.tgz",
                            "--from-image", src, "--out", self.t + "/out", *args],
                           capture_output=True, stdin=subprocess.DEVNULL, text=True, env=self.env)
        line = lambda pre: next((ln for ln in p.stdout.splitlines() if ln.startswith(pre)), "")  # noqa: E731
        return p, line("recipe:"), line("images:")


class TestArgs(Case):
    def test_defaults_are_19_to_20_on_the_official_images(self):
        p, recipe, images = self.rehearse()
        self.assertEqual(p.returncode, 1, p.stdout)  # the stub refuses the network: the run stops there
        self.assertIn(f"target odoo:20.0 source {SRC}; series 19.0 -> 20.0", images, p.stdout)
        self.assertIn("install=none pre-src-sql=none gate", recipe)
        self.assertIn("network create --internal", text_of(self.log))

    def test_versions_and_images_are_arguments(self):
        p, _, images = self.rehearse("--from", "18.0", "--to", "19.0", "--to-image", "registry.example/odoo:19.0-x",
                                     src="odoo:18.0-20250101")
        self.assertIn("target registry.example/odoo:19.0-x source odoo:18.0-20250101; series 18.0 -> 19.0", images, p.stdout)

    def test_a_floating_source_tag_is_a_control_run(self):
        for img in ("odoo:19.0", "odoo:19", "odoo", "odoo:latest", "docker.io/library/odoo:19.0"):
            _, recipe, _ = self.rehearse(src=img)
            self.assertIn("CONTROL, NOT A GATE: source image", recipe, img)
        for img in (SRC, "docker.io/library/" + SRC, "odoo@sha256:" + "a" * 64):
            _, recipe, _ = self.rehearse(src=img)
            self.assertNotIn("CONTROL", recipe, img)

    def test_bad_arguments_exit_2_before_docker(self):
        for args in (("--label", "a b"), ("--label", "*"), ("--prefix", "Bad Prefix"), ("--from", "19"),
                     ("--to", "x"), ("--analysis", self.t + "/nope"), ("--colour", "blue"),
                     ("--addons", self.t, "--to", "20.0")):  # --addons across series needs --src-addons
            p, _, _ = self.rehearse(*args)
            self.assertEqual(p.returncode, 2, (args, p.stdout))
        self.assertEqual(text_of(self.log), "")

    def test_containers_carry_the_prefix_and_label(self):
        self.rehearse("--prefix", "mylab")
        self.assertIn("mylab-rt-net", text_of(self.log))


    def test_the_prefix_namespaces_the_default_paths(self):
        for prefix in ("alice", "bob"):
            subprocess.run([REHEARSE, "--label", "rt", "--prefix", prefix, "--dump", self.t + "/d.dump", "--filestore",
                            self.t + "/f.tgz", "--from-image", SRC], capture_output=True, stdin=subprocess.DEVNULL,
                           text=True, env=self.env)
        home = os.path.join(self.t, ".local", "share", "odoo-upgrade-rehearse")
        self.assertEqual(sorted(os.listdir(home)), ["alice-rt", "bob-rt"])
        self.assertTrue(os.path.isfile(os.path.join(home, "alice-rt", "out", "rehearse.log")))

    def test_cleanup_removes_only_this_runs_containers(self):
        # docker stub: ps filters a container list as docker does (name= is a regex, label= exact), rm is logged
        with open(os.path.join(self.t, "bin", "docker"), "w") as f:
            f.write("#!/usr/bin/env bash\n"
                    "if [ \"$1\" = ps ]; then shift; flt=\"\"\n"
                    "  while [ $# -gt 0 ]; do [ \"$1\" = --filter ] && flt=$2; shift; done\n"
                    "  while read -r name lab; do case $flt in\n"
                    "    name=*) [[ /$name =~ ${flt#name=} || $name =~ ${flt#name=} ]] && echo \"$name\" ;;\n"
                    "    label=*) [ \"$lab\" = \"${flt#label=}\" ] && echo \"$name\" ;; esac; done < \"$CONTAINERS\"\n"
                    "elif [ \"$1\" = rm ]; then echo \"$*\" >> \"$STUB_LOG\"; fi\n")
        containers = self.put("containers", "rehearse-a-hook-db rehearse.run=rehearse-a-hook\n"
                                            "rehearse-a-hook-1 rehearse.run=rehearse-a\n")
        script = (f"p=rehearse-a db=rehearse-a-db net=rehearse-a-net run_label=rehearse.run=rehearse-a work={self.t}/w\n"
                  + function("cleanup") + "cleanup\n")
        subprocess.run(["bash", "-c", script], capture_output=True, stdin=subprocess.DEVNULL, text=True,
                       env={**self.env, "CONTAINERS": containers})
        removed = text_of(self.log).split()
        self.assertIn("rehearse-a-hook-1", removed)
        self.assertNotIn("rehearse-a-hook-db", removed)  # another run's (label a-hook) database


class TestGateFile(Case):
    def test_a_valid_gate_file_is_the_recipe(self):
        g = self.gate(pre_src_sql=self.files["pre1"] + "," + self.files["pre2"], install="mod_a,mod_b", signer="jane.doe")
        p, recipe, _ = self.rehearse("--gate-file", g)
        self.assertIn("install=mod_a,mod_b pre-src-sql=" + self.files["pre1"] + " " + self.files["pre2"] + " gate", recipe, p.stdout)
        self.assertIn("gate-file " + g, p.stdout)

    def test_relative_paths_resolve_against_the_gate_file(self):
        g = self.gate(hook="hook", narrowings="narrowings", neutralize_sql="./neutralize_sql")
        p, recipe, _ = self.rehearse("--gate-file", g)
        self.assertEqual(p.returncode, 1, p.stdout)  # parsed; stopped at the network
        self.assertNotIn("CONTROL", recipe)

    def test_the_pin_decides_gate_or_control(self):
        _, recipe, _ = self.rehearse("--gate-file", self.gate(pin=SRC))
        self.assertNotIn("CONTROL", recipe)
        for img in ("odoo:19.0-20260723", "odoo:19.0"):
            _, recipe, _ = self.rehearse("--gate-file", self.gate(pin=SRC), src=img)
            self.assertIn(f"CONTROL, NOT A GATE: source image {img} is not the gate pin {SRC}", recipe, img)

    def test_a_registry_host_is_part_of_the_reference(self):
        for img in ("other.registry/" + SRC, "localhost:5000/" + SRC):
            _, recipe, _ = self.rehearse("--gate-file", self.gate(pin=SRC), src=img)
            self.assertIn("is not the gate pin", recipe, img)
            _, recipe, _ = self.rehearse(src=img)
            self.assertIn("CONTROL, NOT A GATE: source image", recipe, img)
        _, recipe, _ = self.rehearse("--gate-file", self.gate(pin="other.registry/" + SRC), src="other.registry/" + SRC)
        self.assertNotIn("CONTROL", recipe)

    def test_a_pinned_digest_must_be_the_local_image(self):
        pin = SRC + "@sha256:" + "b" * 64
        for inspect, control in (("sha256:" + "c" * 64 + " odoo@sha256:" + "b" * 64, False),
                                 ("sha256:" + "b" * 64, False),
                                 ("sha256:" + "c" * 64 + " odoo@sha256:" + "d" * 64, True), ("", True)):
            with open(os.path.join(self.t, "bin", "docker"), "w") as f:
                f.write("#!/usr/bin/env bash\necho \"$*\" >> \"$STUB_LOG\"\n"
                        f"[ \"$1 $2\" = \"image inspect\" ] && [ -n \"{inspect}\" ] && {{ echo \"{inspect} \"; exit 0; }}\nexit 1\n")
            _, recipe, _ = self.rehearse("--gate-file", self.gate(pin=pin))
            self.assertEqual("is not the gate pin's digest" in recipe, control, (inspect, recipe))

    def test_containers_run_by_image_id_not_by_tag(self):
        # #10: a tag moved after the checks must not change what runs. The tag resolves to an id once, and the dated-build
        # check, like every later container, runs that id
        ident = "sha256:" + "e" * 64
        with open(os.path.join(self.t, "bin", "docker"), "w") as f:
            f.write("#!/usr/bin/env bash\necho \"$*\" >> \"$STUB_LOG\"\n"
                    f"[ \"$1 $2\" = \"image inspect\" ] && {{ echo {ident}; exit 0; }}\n"
                    "[ \"$1\" = network ] && [ \"$2\" = create ] && exit 0\nexit 1\n")
        self.rehearse()
        log = text_of(self.log)
        self.assertIn(f"dpkg-query {ident} ", log)
        self.assertNotIn(f"dpkg-query {SRC} ", log)
        # and no later stage starts a container from the tag
        script = text_of(REHEARSE)
        for n, line in enumerate(script.splitlines(), 1):
            if re.search(r'"\$(src)?image"', line):
                self.assertFalse(re.search(r"docker run|--entrypoint|odoo_run|odoo_shell|snapshot |http_side |probe_side ", line),
                                 f"bin line {n} runs a container by tag: {line.strip()}")

    def test_the_same_tag_on_both_sides_checks_each_id_it_resolved(self):
        # #10: source and target on one dated tag resolve separately; a tag moved between the two lookups gives two
        # ids, and the dated-build check must run on each of them, not twice on the target's
        with open(os.path.join(self.t, "bin", "docker"), "w") as f:
            f.write("#!/usr/bin/env bash\necho \"$*\" >> \"$STUB_LOG\"\n"
                    "if [ \"$1 $2\" = \"image inspect\" ]; then n=$(( $(cat \"$STUB_LOG.n\" 2>/dev/null || echo 0) + 1 ))\n"
                    "  echo $n > \"$STUB_LOG.n\"; printf 'sha256:%064d\\n' $n; exit 0; fi\n"
                    "case \" $* \" in *\" dpkg-query \"*) echo 19.0.20260101; exit 0 ;; esac\n"
                    "[ \"$1\" = network ] && [ \"$2\" = create ] && exit 0\nexit 1\n")
        self.rehearse("--from", "19.0", "--to", "19.0", "--to-image", SRC)
        ids = re.findall(r"dpkg-query (sha256:[0-9]{64}) ", text_of(self.log))
        self.assertEqual(sorted(set(ids)), ["sha256:" + "%064d" % 1, "sha256:" + "%064d" % 2], text_of(self.log))

    def test_a_pin_naming_a_floating_tag_is_a_control(self):
        _, recipe, _ = self.rehearse("--gate-file", self.gate(pin="odoo:19.0"), src="odoo:19.0")
        self.assertIn("CONTROL, NOT A GATE: source image odoo:19.0 is a floating tag", recipe)
        pin = "odoo:19.0@sha256:" + "b" * 64  # a floating tag whose digest the pin fixes, and the local image has
        with open(os.path.join(self.t, "bin", "docker"), "w") as f:
            f.write("#!/usr/bin/env bash\necho \"$*\" >> \"$STUB_LOG\"\n"
                    f"[ \"$1 $2\" = \"image inspect\" ] && {{ echo \"sha256:{'c' * 64} odoo@sha256:{'b' * 64} \"; exit 0; }}\nexit 1\n")
        _, recipe, _ = self.rehearse("--gate-file", self.gate(pin=pin), src="odoo:19.0")
        self.assertNotIn("CONTROL", recipe)
        # a digest on the source only: the floating pin still names what production pulls
        _, recipe, _ = self.rehearse("--gate-file", self.gate(pin="odoo:19.0"), src="odoo:19.0@sha256:" + "a" * 64)
        self.assertIn("is a floating tag, not a dated build or digest", recipe)

    def assert_refused(self, gate_path, why):
        p, _, _ = self.rehearse("--gate-file", gate_path)
        self.assertEqual(p.returncode, 2, (why, p.stdout))
        self.assertIn("gate file", p.stdout, why)
        self.assertEqual(text_of(self.log), "", f"{why}: docker was called before the gate file was checked")

    def test_bad_gate_files_are_refused_before_docker(self):
        self.assert_refused(self.t + "/gate/absent.conf", "missing gate file")
        self.assert_refused(self.gate(drop=("neutralize_check_sql",)), "neutralize SQL without its check")
        self.assert_refused(self.gate(drop=("neutralize_sql",)), "check SQL without the neutralize SQL")
        self.assert_refused(self.gate(colour="blue"), "unknown key")
        self.assert_refused(self.put("gate/dup.conf", text_of(self.gate()) + "install=a\ninstall=b\n"), "duplicate key")
        self.assert_refused(self.put("gate/junk.conf", text_of(self.gate()) + "not a pair\n"), "not key=value")
        self.assert_refused(self.put("gate/emptyv.conf", text_of(self.gate()) + "install=\n"), "empty value")
        self.assert_refused(self.gate(hook=self.t + "/gate/nope.sh"), "missing file")
        self.assert_refused(self.gate(hook="nope.sh"), "missing relative file")
        self.assert_refused(self.gate(pre_src_sql=self.files["pre1"] + ",rel.sql"), "missing relative pre-src file")
        self.assert_refused(self.gate(neutralize_check_sql=self.put("gate/empty.sql", "")), "empty check SQL")
        self.assert_refused(self.gate(neutralize_sql=self.put("gate/empty2.sql", "")), "empty neutralize SQL")
        self.assert_refused(self.gate(hook=self.put("gate/empty.sh", "")), "empty hook")
        self.assert_refused(self.gate(narrowings=self.put("gate/sp ace.tsv", "")), "whitespace in a path")
        self.assert_refused(self.gate(install="mod_a;rm"), "install list")
        self.assert_refused(self.gate(signer="jane doe"), "signer with a space")
        self.assert_refused(self.gate(signer=".*"), "signer with regex characters")
        self.assert_refused(self.gate(pin="odoo:19.0 x"), "pin with a space")

    def test_the_gate_file_is_never_sourced(self):
        marker = self.t + "/sourced"
        # a well-formed key=value line: sourcing (or eval) would run the substitution; the parser refuses the value
        g = self.put("gate/evil.conf", text_of(self.gate()) + f"install=$(touch {marker})\n")
        p, _, _ = self.rehearse("--gate-file", g)
        self.assertEqual(p.returncode, 2, p.stdout)
        self.assertFalse(os.path.exists(marker))

    def test_path_values_are_strict(self):
        pre = self.files["pre1"]
        glob = self.put("gate/q1.sql", "SELECT 1;\n")
        self.put("gate/q[1].sql", "SELECT 1;\n")
        self.assert_refused(self.gate(neutralize_sql=pre + "," + self.files["pre2"]), "comma in a single-file key")
        self.assert_refused(self.gate(narrowings=self.put("gate/col:on.tsv", "")), "colon breaks docker -v")
        self.assert_refused(self.gate(pre_src_sql=glob.replace("q1", "q[1]")), "glob in pre_src_sql")
        self.assert_refused(self.put("gate/crlf.conf", text_of(self.gate()).replace("\n", "\r\n")), "CRLF lines")

    def test_an_inherited_g_variable_never_fills_a_key(self):
        self.env["g_neutralize_check_sql"] = self.files["neutralize_check_sql"]
        self.assert_refused(self.gate(drop=("neutralize_check_sql",)), "g_neutralize_check_sql from the environment")


class TestNeutralize(unittest.TestCase):
    """neutralize() (cut from the script, psql_db stubbed to log which file it was fed)."""

    def run_neutralize(self, gate=True, failing=""):
        t = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, t)
        names = {}
        for n in ("gate-neutralize.sql", "gate-check.sql"):
            names[n] = os.path.join(t, n)
            with open(names[n], "w") as f:
                f.write(f"-- {n}\n")
        stub = f"""
psql_db() {{
  if [ "$#" -gt 1 ]; then echo other-uuid; return 0; fi
  local first; first=$(head -c 300); echo "fed: $first" | head -1 >> {t}/fed.log
  case "$first" in *"{failing or 'NOTHING'}"*) return 3 ;; esac
}}
"""
        assign = (f"g_neutralize_sql={names['gate-neutralize.sql']} g_neutralize_check_sql={names['gate-check.sql']}"
                  if gate else "g_neutralize_sql= g_neutralize_check_sql=")
        script = stub + function("neutralize") + f"\nhere={REPO} prod_uuid=prod {assign}\nneutralize src; echo RC=$?\n"
        p = subprocess.run(["bash", "-c", script], capture_output=True, stdin=subprocess.DEVNULL, text=True)
        fed = text_of(os.path.join(t, "fed.log")) if os.path.exists(os.path.join(t, "fed.log")) else ""
        return p.stdout.rsplit("RC=", 1)[-1].strip(), fed

    def test_the_gate_runs_its_neutralize_and_check_sql_after_the_tools(self):
        rc, fed = self.run_neutralize()
        self.assertEqual(rc, "0", fed)
        order = fed.splitlines()
        self.assertEqual(len(order), 4, fed)
        self.assertIn("Neutralize a restored copy", order[0])
        self.assertIn("gate-neutralize.sql", order[1])
        self.assertIn("Fail-closed check", order[2])
        self.assertIn("gate-check.sql", order[3])

    def test_a_failing_gate_file_fails_the_neutralization(self):
        for which in ("gate-check.sql", "gate-neutralize.sql"):
            rc, fed = self.run_neutralize(failing=which)
            self.assertNotEqual(rc, "0", (which, fed))

    def test_without_a_gate_only_the_tools_sql_runs(self):
        rc, fed = self.run_neutralize(gate=False)
        self.assertEqual(rc, "0", fed)
        self.assertEqual(len(fed.splitlines()), 2, fed)
        self.assertNotIn("gate-", fed)

    def test_an_unchanged_database_uuid_fails(self):
        t = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, t)
        script = ("psql_db() { if [ \"$#\" -gt 1 ]; then echo prod; fi; cat > /dev/null 2>&1 || true; }\n" +
                  function("neutralize") + f"\nhere={REPO} prod_uuid=prod g_neutralize_sql= g_neutralize_check_sql=\n"
                  "neutralize src < /dev/null; echo RC=$?\n")
        p = subprocess.run(["bash", "-c", script], capture_output=True, stdin=subprocess.DEVNULL, text=True)
        self.assertEqual(p.stdout.rsplit("RC=", 1)[-1].strip(), "1", p.stdout + p.stderr)


class TestGateCheckBites(unittest.TestCase):
    def bites(self, psql_rc, msg=""):
        t = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, t)
        script = (f"psql_db() {{ cat > /dev/null; printf '%s\\n' \"$MSG\"; return {psql_rc}; }}\nexport MSG\n" +
                  function("gate_check_bites") +
                  f"\nout={t} g_neutralize_check_sql=/dev/null\ngate_check_bites; echo RC=$?\n")
        p = subprocess.run(["bash", "-c", script], capture_output=True, stdin=subprocess.DEVNULL, text=True, env={**os.environ, "MSG": msg})
        return p.stdout.rsplit("RC=", 1)[-1].strip()

    def test_a_check_that_passes_on_the_raw_copy_is_flagged(self):
        self.assertEqual(self.bites(0), "1")

    def test_only_a_raise_on_the_raw_copy_counts(self):
        """An undefined table on the raw copy is not the check catching a leftover."""
        self.assertEqual(self.bites(3, 'psql:<stdin>:4: ERROR:  P0001: leftover token\nERROR:  P0001: leftover'), "0")
        self.assertEqual(self.bites(3, 'ERROR:  42P01: relation "x" does not exist'), "1")
        self.assertEqual(self.bites(3, 'ERROR:  42601: syntax error at or near "SELEC"'), "1")
        self.assertEqual(self.bites(3, ''), "1")

    def test_a_check_that_cannot_fail_makes_the_run_a_control(self):
        """The harness line itself, with stage() stubbed: a check that passes on the raw copy adds a control reason,
        which the report's verdict line prints as "control, not a gate"."""
        text = text_of(REHEARSE)
        line = next(ln for ln in text.splitlines() if "stage gate-check-bites" in ln)
        self.assertLess(text.index(line), text.index("stage neutralize-src"))
        for rc, n in ((0, "0"), (1, "1")):
            script = f"g_neutralize_check_sql=/x control=()\nstage() {{ return {rc}; }}\n{line}\necho N=${{#control[@]}}\n"
            p = subprocess.run(["bash", "-c", script], capture_output=True, stdin=subprocess.DEVNULL, text=True)
            self.assertEqual(p.stdout.strip().splitlines()[-1], "N=" + n, (rc, p.stdout + p.stderr))
        self.assertIn("(control, not a gate: ${control[*]})", text)


class TestGatePinFiles(unittest.TestCase):
    def test_the_run_reads_private_hashed_copies(self):
        t = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, t)
        os.makedirs(os.path.join(t, "work"))
        os.makedirs(os.path.join(t, "out"))
        src = {}
        for k in ("neutralize_sql", "neutralize_check_sql", "hook", "narrowings", "widenings", "pre1", "pre2"):
            src[k] = os.path.join(t, k)
            with open(src[k], "w") as f:
                f.write(k + "\n")
        assign = " ".join(f"g_{k}={src[k]}" for k in ("neutralize_sql", "neutralize_check_sql", "hook",
                                                      "narrowings", "widenings"))
        script = ('GATE_FILES="neutralize_sql neutralize_check_sql hook narrowings widenings pre_src_sql"\n' +
                  function("gate_pin_files") + f"\nwork={t}/work out={t}/out {assign} g_pre_src_sql={src['pre1']},{src['pre2']}\n"
                  "gate_pin_files > /dev/null || exit 9\n"
                  "echo \"$g_hook|$g_narrowings|$g_pre_src_sql|$presql\"\n")
        p = subprocess.run(["bash", "-c", script], capture_output=True, stdin=subprocess.DEVNULL, text=True)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        hook, narrow, pre, presql = p.stdout.strip().split("|")
        for path in (hook, narrow) + tuple(pre.split(",")):
            self.assertTrue(path.startswith(t + "/work/gate/"), path)
            self.assertTrue(os.path.isfile(path), path)
        self.assertEqual(pre, presql)
        self.assertEqual(len(pre.split(",")), 2)
        listing = text_of(os.path.join(t, "out", "gate-files.txt"))
        self.assertEqual(len(listing.splitlines()), 7, listing)
        self.assertIn("hook " + src["hook"] + " sha256 ", listing)
        with open(src["hook"], "w") as f:  # editing the source after the copy does not reach the run
            f.write("changed\n")
        self.assertEqual(text_of(hook), "hook\n")


class TestVerifyArgs(unittest.TestCase):
    """verify() (cut from the script) with a docker stub that logs its arguments."""

    def verify_call(self, gate):
        t = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, t)
        g = ("g_narrowings=/abs/n.tsv g_widenings=/abs/w.tsv g_signer=jane.doe" if gate
             else "g_narrowings= g_widenings= g_signer=")
        script = (f'docker() {{ printf "%s\\n" "$@" > {t}/args; }}\n' + function("verify") +
                  f"\nhere={REPO} ou= out={t} work={t} p=x-rt db=x-rt-db srcimage_id=img image_id=sha256:tgt memory=6g an=() {g}\n"
                  "verify run\n")
        subprocess.run(["bash", "-c", script], capture_output=True, stdin=subprocess.DEVNULL, text=True)
        return text_of(os.path.join(t, "args")).splitlines()

    def test_the_gate_tsvs_and_signer_reach_the_verifier(self):
        args = self.verify_call(True)
        self.assertIn("/abs/n.tsv:/gate/narrowings.tsv:ro", args)
        self.assertIn("/abs/w.tsv:/gate/widenings.tsv:ro", args)
        self.assertEqual(args[args.index("--narrowings") + 1], "/gate/narrowings.tsv")
        self.assertEqual(args[args.index("--widenings") + 1], "/gate/widenings.tsv")
        self.assertEqual(args[args.index("--signer") + 1], "jane.doe")

    def test_the_verifier_gets_the_rendition_pins_and_the_target_image_id(self):
        # the pins name the image they were computed in; the verifier FAILs pins of another image, so it must know the -u's
        for gate in (True, False):
            args = self.verify_call(gate)
            self.assertIn("--rendition-pins", args)
            self.assertIn("--target-image", args)
            self.assertEqual(args[args.index("--rendition-pins") + 1], "/out/rendition-pins.json")
            self.assertEqual(args[args.index("--target-image") + 1], "sha256:tgt")

    def test_the_pins_are_computed_in_the_target_image_offline(self):
        t = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, t)
        script = (f'docker() {{ printf "%s\\n" "$@" > {t}/args; }}\n' + function("rendition_pins") +
                  f"\nhere={REPO} out={t} p=x-rt memory=6g image_id=sha256:tgt srcimage_id=sha256:src apath=/mnt/a0,/core "
                  "envs=() mounts=()\nrendition_pins\n")
        subprocess.run(["bash", "-c", script], capture_output=True, stdin=subprocess.DEVNULL, text=True)
        args = text_of(os.path.join(t, "args")).splitlines()
        self.assertEqual(args[args.index("--network") + 1], "none")
        self.assertEqual(args[args.index("--entrypoint") + 2], "sha256:tgt")
        self.assertEqual(args[-4:], ["/t/pin_renditions.py", "sha256:tgt", "/out/rendition-pins.json", "/mnt/a0,/core"])

    def test_without_a_gate_no_access_rows_and_no_signer(self):
        args = self.verify_call(False)
        for flag in ("--narrowings", "--widenings", "--signer", "--analysis", "--removed-data"):
            self.assertNotIn(flag, args)
        self.assertFalse(any("/gate/" in a for a in args), args)


class TestHooks(unittest.TestCase):
    def run_hooks(self, hook_body=None, env=None, extra=None):
        t = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, t)
        g = ""
        if hook_body is not None:
            g = os.path.join(t, "gate-hook.sh")
            with open(g, "w") as f:
                f.write(hook_body)
        env = {"PATH": os.environ["PATH"], **(env or {})}
        if extra is not None:
            env["REHEARSE_HOOK"] = os.path.join(t, "extra.sh")
            with open(env["REHEARSE_HOOK"], "w") as f:
                f.write(extra)
        script = f'''set -uo pipefail
here={t} verdict=0 log= g_hook={g}
stage() {{ local n=$1; shift; "$@"; local rc=$?; log+="$n=$rc "; return $rc; }}
. {HOOKS}
run_hooks
echo "verdict=$verdict stages=$log"'''
        p = subprocess.run(["bash", "-c", script], capture_output=True, stdin=subprocess.DEVNULL, text=True, env=env)
        return p.stdout.strip().splitlines()[-1], p.stdout

    def test_an_exported_hook_function_does_not_stand_in(self):
        env = {"BASH_FUNC_hook%%": "() { return 0; }"}
        last, out = self.run_hooks("hooks() { return 0; }\n", env=env)
        self.assertIn("verdict=1", last, out)
        self.assertIn("defines no hook()", out)

    def test_a_hook_that_exits_instead_of_returning_fails(self):
        for body in ("exit 0\nhook() { return 0; }\n", "hook() { exit 0; }\n"):
            last, out = self.run_hooks(body)
            self.assertIn("verdict=1", last, (body, out))
            self.assertIn("did not return", out)

    def test_no_hook_named_runs_no_stage(self):
        last, out = self.run_hooks(None)
        self.assertEqual(last, "verdict=0 stages=", out)

    def test_failing_and_passing_gate_hook(self):
        self.assertIn("verdict=1", self.run_hooks("hook() { return 1; }\n")[0])
        last, out = self.run_hooks("hook() { return 0; }\n")
        self.assertIn("verdict=0 stages=hook-gate=0", last, out)

    def test_an_extra_hook_runs_and_can_fail(self):
        last, out = self.run_hooks("hook() { return 0; }\n", extra="hook() { return 1; }\n")
        self.assertIn("verdict=1 stages=hook-gate=0 hook-extra=1", last, out)

    def test_a_named_hook_stage_that_never_ran_fails_the_run(self):
        """The harness tail: a hook library whose run_hooks does nothing must not leave a run at PASS."""
        text = text_of(REHEARSE)
        start = text.index("# the gate's hook (mandatory once named)")
        tail = text[start:text.index("\ntotal=", start)]
        t = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, t)
        os.makedirs(os.path.join(t, "bin"))
        with open(os.path.join(t, "bin", "hooks.sh"), "w") as f:
            f.write("run_hooks() { :; }\n")
        for g, want in (("/some/hook.sh", "verdict=1"), ("", "verdict=0")):
            script = f"set -uo pipefail\nhere={t} out={t} verdict=0 g_hook={g}\n: > {t}/timings.tsv\n{tail}\necho verdict=$verdict\n"
            p = subprocess.run(["bash", "-c", script], capture_output=True, stdin=subprocess.DEVNULL, text=True)
            self.assertEqual(p.stdout.strip().splitlines()[-1], want, (g, p.stdout + p.stderr))


class TestWebsiteAbsent(unittest.TestCase):
    """A copy without the website module: the page lines SKIP only when website is installed on neither side."""

    def lines(self, web, sh=None, dh=None):
        import parity_verify as pv
        run = pv.Run()
        empty = {"health": True, "pages": {}}
        pv.check_website(run, {"pages": []}, sh or empty, dh or empty, web)
        return [(r["status"], r["check"]) for r in run.results if r["area"] == "website"]

    def test_no_website_on_either_side_skips(self):
        self.assertEqual(self.lines((False, False)), [("SKIP", "published pages answer HTTP 200")])

    def test_website_appearing_on_the_target_fails(self):
        self.assertEqual(self.lines((False, True))[0][0], "FAIL")

    def test_installed_or_unknown_stays_fail_closed(self):
        for web in ((True, True), (True, False), None):
            self.assertIn(("FAIL", "published pages answer HTTP 200"), self.lines(web), web)

    def test_tamper_7_skips_only_without_website(self):
        self.assertIn("tamper 7: SKIP, website not installed on the source", text_of(REHEARSE))


class TestCannotPassProof(unittest.TestCase):
    """Each tamper must FAIL its own check line, and a proof against a FAIL baseline is not judged."""

    def test_every_tamper_names_its_own_check_line(self):
        calls = re.findall(r"^\s*proof_run (.*?) \|\| ok=1$", function("cannot_pass"), re.M)
        self.assertEqual(len(calls), 4, calls)
        for args in calls:
            self.assertRegex(args, r'^\S+ \S+ "[a-z-]+: [^"]+"$', args)

    def verdict(self, vrc, rc):
        t = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, t)
        with open(os.path.join(t, "timings.tsv"), "w") as f:
            f.write(f"verify\t1\t{vrc}\ncannot-pass-proof\t1\t{rc}\n")
        script = f"out={t}{'' if vrc is None else f' vrc={vrc}'}\n{function('proof_verdict')}proof_verdict\n"
        return subprocess.run(["bash", "-c", script], capture_output=True, stdin=subprocess.DEVNULL, text=True).stdout.strip()

    def test_a_proof_on_a_failing_baseline_is_not_judged(self):
        for vrc in (1, None):
            self.assertTrue(self.verdict(vrc, 0).startswith("not judged"), vrc)

    def test_a_proof_on_a_passing_baseline_is_held_or_not(self):
        self.assertEqual(self.verdict(0, 0), "held")
        self.assertEqual(self.verdict(0, 1), "DID NOT HOLD")

    def tamper_1(self, name, setup=None):
        t = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, t)
        fs = os.path.join(t, "w", "data", "filestore", "mig")
        os.makedirs(os.path.join(fs, "ab"))
        for rel, body in (("w/victim", "victim"), ("w/victim.rehearsebak", "an older backup"),
                          ("w/data/filestore/mig/ab/" + "a" * 40, "content")):
            with open(os.path.join(t, rel), "w") as f:
                f.write(body)
        if setup:
            setup(t)
        stubs = (f"here={REPO} work={t}/w out={t}\n"
                 f"psql_db() {{ case \"$*\" in *store_fname*) echo \"$*\" > {t}/attachment.sql; echo '7 {name}' ;; esac;"
                 " return 0; }\n"
                 "proof_run() { [ -e \"$work/data/filestore/mig/ab/" + "a" * 40 + "\" ] || echo PROOF-SAW-IT-MISSING; }\n"
                 "probe_tampers() { :; }; manifest_tampers() { :; }; removed_data_tampers() { :; }; verify() { :; }\n")
        p = subprocess.run(["bash", "-c", stubs + function("cannot_pass") + "cannot_pass; echo rc=$?\n"],
                           capture_output=True, stdin=subprocess.DEVNULL, text=True)
        files = {rel: text_of(os.path.join(t, rel)) if os.path.exists(os.path.join(t, rel)) else None
                 for rel in ("w/victim", "w/victim.rehearsebak", "w/data/filestore/mig/ab/" + "a" * 40,
                             "w/outside/" + "c" * 40, "attachment.sql")}
        return p.stdout, files

    def manifest_tampers(self, row_rc):
        """manifest_tampers with psql stubbed: every lookup finds nothing, tamper 32's row lookup returns ROW_RC"""
        stubs = ("psql_db() { case \"$*\" in *to_regclass*) echo t ;; *\"res_field = 'image_256'\"*) return " + str(row_rc) + " ;;"
                 " esac; return 0; }\ndb_tamper() { return 0; }; listed() { return 0; }\n")
        p = subprocess.run(["bash", "-c", stubs + function("manifest_tampers") + "manifest_tampers; echo rc=$?\n"],
                           capture_output=True, stdin=subprocess.DEVNULL, text=True)
        return p.stdout

    def test_tamper_32_counts_a_failed_lookup_and_skips_only_an_empty_one(self):
        # (tampers 10, 12 and 15 count their own empty lookups as not FAILing: the stub's copy has none of their rows)
        failed, empty = self.manifest_tampers(1), self.manifest_tampers(0)
        self.assertIn("-- tamper 32: the lookup failed, counted as not FAILing", failed)
        self.assertIn("-- tamper 32: SKIP, -u made no extra image with an image_256 file for a template holding one", empty)
        self.assertIn("manifest tampers not FAILing as required: 4", failed)
        self.assertIn("manifest tampers not FAILing as required: 3", empty)

    def test_tamper_1_never_moves_a_file_outside_the_filestore(self):
        out, files = self.tamper_1("../../../victim")  # a store_fname from the copy
        self.assertEqual(files["w/victim"], "victim", out)
        self.assertEqual(files["w/victim.rehearsebak"], "an older backup", out)
        self.assertNotIn("PROOF-SAW-IT-MISSING", out)
        self.assertIn("rc=1", out)  # the proof cannot be run as asked: it does not hold

    def test_tamper_1_never_moves_through_a_symlinked_directory(self):
        def setup(t):  # the copy's filestore has a prefix dir that is a link to a dir outside it
            os.makedirs(os.path.join(t, "w", "outside"))
            with open(os.path.join(t, "w", "outside", "c" * 40), "w") as f:
                f.write("outside")
            os.symlink(os.path.join(t, "w", "outside"), os.path.join(t, "w", "data", "filestore", "mig", "cd"))
        out, files = self.tamper_1("cd/" + "c" * 40, setup)
        self.assertEqual(files["w/outside/" + "c" * 40], "outside", out)
        self.assertNotIn("PROOF-SAW-IT-MISSING", out)
        self.assertIn("rc=1", out)

    def test_tamper_1_never_writes_over_a_dangling_backup_link(self):
        def setup(t):
            os.symlink(os.path.join(t, "w", "planted"),
                       os.path.join(t, "w", "data", "filestore", "mig", "ab", "a" * 40 + ".rehearsebak"))
        out, files = self.tamper_1("ab/" + "a" * 40, setup)
        self.assertEqual(files["w/data/filestore/mig/ab/" + "a" * 40], "content", out)
        self.assertNotIn("PROOF-SAW-IT-MISSING", out)
        self.assertIn("rc=1", out)

    @unittest.skipUnless(os.environ.get("REHEARSE_TEST_PG"), "REHEARSE_TEST_PG not set (needs a throwaway PostgreSQL)")
    def test_tamper_1_picks_a_stored_attachment_of_any_form(self):
        # a copy whose only stored attachment has another form must reach the "not moved" branch (proof not
        # held), not read as a copy with no stored attachment
        import psycopg2
        _, files = self.tamper_1("ab/" + "a" * 40)
        sql = files["attachment.sql"].split("-c ", 1)[1].strip()
        conn = psycopg2.connect(os.environ["REHEARSE_TEST_PG"])
        self.addCleanup(conn.close)
        cr = conn.cursor()
        cr.execute("CREATE TEMP TABLE ir_attachment (id int, store_fname text, url text)")
        cr.execute("INSERT INTO ir_attachment VALUES (7, 'custom/blob', NULL), (8, NULL, NULL)")
        cr.execute(sql)
        self.assertEqual(cr.fetchall(), [(7, "custom/blob")])
        cr.execute("INSERT INTO ir_attachment VALUES (9, 'ab/" + "a" * 40 + "', NULL)")
        cr.execute(sql)
        self.assertEqual(cr.fetchall(), [(9, "ab/" + "a" * 40)])  # Odoo's own form first

    def test_tamper_1_moves_an_odoo_store_fname_aside_and_back(self):
        out, files = self.tamper_1("ab/" + "a" * 40)
        self.assertIn("PROOF-SAW-IT-MISSING", out)
        self.assertEqual(files["w/data/filestore/mig/ab/" + "a" * 40], "content", out)


class TestVerifierCli(unittest.TestCase):
    def test_a_bad_signer_is_refused(self):
        p = subprocess.run([sys.executable, os.path.join(REPO, "tools", "parity_verify.py"), "--signer", "a b",
                            "--src-dsn", "x", "--dst-dsn", "x", "--src-filestore", "/x", "--dst-filestore", "/x"],
                           capture_output=True, stdin=subprocess.DEVNULL, text=True)
        self.assertEqual(p.returncode, 2, p.stdout + p.stderr)
        self.assertIn("--signer must match", p.stderr)


if __name__ == "__main__":
    unittest.main()
