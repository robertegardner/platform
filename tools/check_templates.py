#!/usr/bin/env python3
"""Static checks for the provisioning templates (terraform/modules/*/*.sh.tpl).

These templates only get rendered by `terraform plan` on thebeast, so a typo is
otherwise found at deploy time. This catches the cheap ones anywhere:

  1. de-template the file and run `bash -n` (shell syntax);
  2. flag an unescaped brace-syntax SHELL variable (`${FOO}` instead of
     `$${FOO}`) — templatefile() would try to interpolate it;
  3. flag a `${name}` that the module's templatefile() map never supplies;
  4. optionally run shellcheck (errors only) on the de-templated script.

usage: check_templates.py [--shellcheck] [paths...]   (default: every *.sh.tpl)
"""
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
DIRECTIVE = re.compile(r"%\{[^}]*\}")                 # %{ if x ~} / %{ endfor }
ESCAPED = "\x00ESC\x00"
INTERP = re.compile(r"\$\{([^}]*)\}")
SHELL_VAR = re.compile(r"^[A-Z_][A-Z0-9_]*($|[:#%/\-+=?\[@*!])")
SIMPLE = re.compile(r"^[a-z_][a-z0-9_]*$")


def template_vars(tpl: pathlib.Path):
    """Names the module passes to templatefile() for this template, or None if
    the call can't be found (then check 3 is skipped)."""
    names, found = set(), False
    for tf in tpl.parent.glob("*.tf"):
        text = tf.read_text()
        for m in re.finditer(r'templatefile\(\s*"[^"]*' + re.escape(tpl.name) + r'"\s*,\s*\{', text):
            found = True
            depth, i = 1, m.end()
            start = i
            while i < len(text) and depth:
                depth += {"{": 1, "}": -1}.get(text[i], 0)
                i += 1
            names |= set(re.findall(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=", text[start:i], re.M))
    return names if found else None


def loop_vars(src: str):
    """Names bound by %{ for a, b in ... } directives."""
    out = set()
    for m in re.finditer(r"%\{\s*for\s+([^}]*?)\s+in\s", src):
        out |= {v.strip() for v in m.group(1).split(",")}
    return out


def detemplate(src: str) -> str:
    """Approximate the rendered script closely enough for `bash -n`."""
    s = src.replace("$${", ESCAPED).replace("%%{", "%{" + ESCAPED)
    s = DIRECTIVE.sub("", s)
    s = INTERP.sub("TFVAR", s)
    return s.replace("%{" + ESCAPED, "%{").replace(ESCAPED, "${")


def check(tpl: pathlib.Path, use_shellcheck=False):
    src = tpl.read_text()
    errors = []
    known = template_vars(tpl)
    bound = loop_vars(src)
    for lineno, line in enumerate(src.splitlines(), 1):
        scrub = line.replace("$${", "")
        for m in INTERP.finditer(scrub):
            expr = m.group(1).strip()
            if SHELL_VAR.match(expr):
                errors.append(f"{tpl}:{lineno}: unescaped shell variable ${{{expr}}} "
                              f"(write $${{{expr}}})")
            elif known is not None and SIMPLE.match(expr) and expr not in known | bound:
                errors.append(f"{tpl}:{lineno}: ${{{expr}}} is not passed to templatefile()")
    with tempfile.NamedTemporaryFile("w", suffix=".sh", delete=False) as f:
        f.write(detemplate(src))
        rendered = f.name
    try:
        r = subprocess.run(["bash", "-n", rendered], capture_output=True, text=True)
        if r.returncode:
            errors.append(f"{tpl}: bash -n failed:\n" +
                          r.stderr.replace(rendered, str(tpl) + " (de-templated)"))
        if use_shellcheck and shutil.which("shellcheck"):
            r = subprocess.run(["shellcheck", "-S", "error", "-s", "bash", "-f", "gcc",
                                # constant-expression checks are artifacts of the TFVAR substitution
                                "-e", "SC2157,SC2050,SC2194,SC2078", rendered],
                               capture_output=True, text=True)
            if r.returncode:
                errors.append(f"{tpl}: shellcheck errors:\n" +
                              r.stdout.replace(rendered, str(tpl) + " (de-templated)"))
    finally:
        pathlib.Path(rendered).unlink(missing_ok=True)
    return errors


def main(argv):
    use_sc = "--shellcheck" in argv
    paths = [pathlib.Path(a) for a in argv if not a.startswith("--")]
    if not paths:
        paths = sorted((ROOT / "terraform" / "modules").glob("*/*.sh.tpl"))
    errors = []
    for p in paths:
        errors += check(p, use_sc)
    for e in errors:
        print(e)
    print(f"check_templates: {len(paths)} templates, {len(errors)} problem(s)")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
