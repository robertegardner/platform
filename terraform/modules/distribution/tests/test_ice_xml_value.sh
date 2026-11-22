#!/usr/bin/env bash
# The distribution provisioner must give fm-duck and icy-pusher the logins of the
# RUNNING icecast.xml, not the tfvars ones (2026-11-22: an apply rendered them from
# tfvars, which had drifted, and /fm-duck.mp3 went off air on 401s).
set -u
HERE="$(cd "$(dirname "$0")" && pwd)"
TPL="$HERE/../provision-icecast.sh.tpl"
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
PASS=0 FAIL=0
ok() { PASS=$((PASS + 1)); }
bad() { FAIL=$((FAIL + 1)); echo "FAIL: $1"; }
eq() { if [ "$2" = "$3" ]; then ok; else bad "$1 (got '$2', want '$3')"; fi; }

# The helper as the box will run it: the marked block, with templatefile()'s $${ -> ${.
sed -n '/^# BEGIN ice_xml_value$/,/^# END ice_xml_value$/p' "$TPL" | sed 's/\$\${/${/g' > "$WORK/fn.sh"
grep 'ice_xml_value()' "$WORK/fn.sh" > /dev/null || { echo "FAIL: helper block not found in the template"; exit 1; }
# shellcheck disable=SC1091
. "$WORK/fn.sh"

cat > "$WORK/icecast.xml" << 'EOF'
<icecast>
    <authentication>
        <source-password>live/Src+pw=1</source-password>
        <relay-password>relay-pw</relay-password>
        <admin-user>boss</admin-user>
        <admin-password>a&amp;b&lt;c&gt;d&quot;e&apos;f</admin-password>
    </authentication>
    <hostname>icecast.example</hostname>
</icecast>
EOF

eq "source password read from the file" "$(ice_xml_value source-password "$WORK/icecast.xml")" 'live/Src+pw=1'
eq "admin user read from the file" "$(ice_xml_value admin-user "$WORK/icecast.xml")" 'boss'
eq "XML entities are decoded" "$(ice_xml_value admin-password "$WORK/icecast.xml")" "a&b<c>d\"e'f"
eq "relay password is not mistaken for the source one" "$(ice_xml_value relay-password "$WORK/icecast.xml")" 'relay-pw'
if ice_xml_value no-such-tag "$WORK/icecast.xml" > /dev/null; then bad "a missing tag must fail"; else ok; fi
: > "$WORK/empty.xml"
if ice_xml_value source-password "$WORK/empty.xml" > /dev/null; then bad "an empty file must fail"; else ok; fi

# The env files must be built from the values read on the box, never from tfvars.
env_lines="$(grep -nE 'MOUNT_URL=|ADMIN_PASS=|ADMIN_USER=' "$TPL")"
case "$env_lines" in *'${source_password}'* | *'${admin_password}'*) bad "an env file is still rendered from a tfvars password" ;; *) ok ;; esac
grep -F 'MOUNT_URL=icecast://source:$${ICE_SOURCE_PW}@' "$TPL" > /dev/null && ok || bad "fm-duck.env does not use the running source password"
grep -F 'ADMIN_PASS=$${ICE_ADMIN_PW}' "$TPL" > /dev/null && ok || bad "icy-pusher.env does not use the running admin password"
# ...and the values must be read after icecast.xml is settled, before the env files.
xml_line="$(grep -n 'cat > /etc/icecast2/icecast.xml' "$TPL" | head -n 1 | cut -d: -f1)"
read_line="$(grep -n '^ICE_SOURCE_PW=' "$TPL" | cut -d: -f1)"
env_line="$(grep -n '> /etc/fm-duck.env' "$TPL" | head -n 1 | cut -d: -f1)"
if [ -n "$xml_line" ] && [ -n "$read_line" ] && [ -n "$env_line" ] && [ "$xml_line" -lt "$read_line" ] && [ "$read_line" -lt "$env_line" ]; then ok; else bad "order: icecast.xml, then read, then env files"; fi

echo "ice_xml_value: $PASS passed, $FAIL failed"
[ "$FAIL" -eq 0 ]
