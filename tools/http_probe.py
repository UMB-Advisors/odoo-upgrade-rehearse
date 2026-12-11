#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""HTTP probe for an Odoo upgrade rehearsal: run in a container on the run's network.

    http_probe.py BASE_URL DB SECRET_DIR PLAN_JSON OUT_JSON

BASE_URL is an Odoo server booted on a throwaway clone. SECRET_DIR holds the probe
API key (key, login, uid) written by probe_odoo.py keygen; the key is read from the
file and never printed or written out. PLAN_JSON is the source snapshot: its page
list is fetched on every side, so both sides answer the same requests.

Records, as booleans and status codes only:
  apikey.xmlrpc_uid   uid that XML-RPC common.authenticate returns for the key
  apikey.json2        HTTP status of POST /json/2/res.users/context_get with the key
  control.*           the same two calls with a wrong key (must be refused)
  pages               [status, Location] per page, redirects not followed, or "ERR <name>"
                      on a transport error; restricted pages are keyed with "|restricted"
"""
import http.client
import json
import sys
import time
import urllib.parse
import xmlrpc.client


def request(base, method, path, body=None, headers=None, timeout=60, want_location=False):
    u = urllib.parse.urlsplit(base)
    c = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=timeout)
    try:
        c.request(method, path, body=body, headers=headers or {})
        r = c.getresponse()
        r.read()
        return [r.status, r.getheader("Location")] if want_location else r.status
    except OSError as e:
        return f"ERR {type(e).__name__}"
    finally:
        c.close()


def main():
    base, db, secret, plan_path, out = sys.argv[1:6]
    for _ in range(180):
        if request(base, "GET", "/web/health", timeout=5) == 200:
            break
        time.sleep(1)
    else:
        json.dump({"health": False}, open(out, "w"))
        print("REHEARSE-HTTP server never became healthy")
        sys.exit(1)

    key = open(f"{secret}/key").read().strip()
    login = open(f"{secret}/login").read().strip()
    uid = int(open(f"{secret}/uid").read().strip())
    res = {"health": True, "expected_uid": uid, "apikey": {}, "control": {}, "pages": {}}

    def auth(k):
        try:
            return xmlrpc.client.ServerProxy(f"{base}/xmlrpc/2/common").authenticate(db, login, k, {})
        except Exception as e:
            return f"ERR {type(e).__name__}"

    def json2(k):
        return request(base, "POST", "/json/2/res.users/context_get", body="{}", headers={
            "Authorization": f"bearer {k}", "X-Odoo-Database": db, "Content-Type": "application/json"})

    wrong = "0" * len(key)
    res["apikey"] = {"xmlrpc_uid": auth(key), "json2": json2(key)}
    res["control"] = {"xmlrpc_uid": auth(wrong), "json2": json2(wrong)}

    plan = json.load(open(plan_path))
    for p in plan.get("pages", []):
        headers = {"Host": p["host"]} if p["host"] else {}
        path = urllib.parse.quote(p["url"], safe="/%?=&")
        key = f"{p['id']}|{p['website']}|{p['url']}" + ("|restricted" if p.get("restricted") else "")
        res["pages"][key] = request(base, "GET", path, headers=headers,
                                                                        want_location=True)
    json.dump(res, open(out, "w"), indent=1)
    ok_pages = sum(isinstance(v, list) and v[0] == 200 for k, v in res["pages"].items() if not k.endswith("|restricted"))
    print(f"REHEARSE-HTTP key xmlrpc {'uid ok' if res['apikey']['xmlrpc_uid'] == uid else 'REFUSED'}, "
          f"json2 {res['apikey']['json2']}; wrong key xmlrpc "
          f"{'refused' if res['control']['xmlrpc_uid'] is False else 'NOT REFUSED'}, json2 {res['control']['json2']}; "
          f"pages {ok_pages}/{len(res['pages'])} HTTP 200")


if __name__ == "__main__":
    main()
