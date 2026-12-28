"""离线检查配套 Go 网关和面板能否共用账号续期锁及等待记录。

在项目根运行 python dev/verify_refresh_interop.py <已验证的配套源码目录>。
只在临时目录使用固定合成账号，Go 通过 -overlay 载入测试，不改动源码目录。
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]

# 使用配套源码自己的测试传输层，没有 HTTP 监听端口或真实凭证。
GO_TEST = r'''
package upstream

import (
    "errors"
    "net/http"
    "os"
    "testing"
    "time"

    "workbuddy2api/internal/auth"
)

func TestPanelRefreshInterop(t *testing.T) {
    path, mode := os.Getenv("WB_INTEROP_FILE"), os.Getenv("WB_INTEROP_MODE")
    buf, err := auth.ReadAuthFile(path)
    if err != nil { t.Fatal(err) }
    a, err := auth.Parse(buf)
    if err != nil || a.UID != "account" || a.RefreshToken != "old-rt" {
        t.Fatal("synthetic credentials required")
    }
    a.FilePath = path
    calls := 0
    c := testClient(func(req *http.Request) (*http.Response, error) {
        calls++
        if calls != 1 || req.Header.Get("X-Refresh-Token") != "old-rt" {
            t.Fatal("unexpected duplicate or wrong credential")
        }
        switch mode {
        case "429":
            reply := jsonResp(429, `{"code":429}`)
            reply.Header = http.Header{"Retry-After":{"43200"}}
            return reply, nil
        case "ambiguous":
            reply := jsonResp(401, `{}`)
            reply.Header = http.Header{"Retry-After":{"741"}}
            return reply, nil
        case "503":
            reply := jsonResp(503, `{"code":503}`)
            reply.Header = http.Header{"Retry-After":{"741"}}
            return reply, nil
        case "crash":
            os.Exit(27)
        case "hold":
            if err := os.WriteFile(path+".inflight", nil, 0600); err != nil { t.Fatal(err) }
            limit := time.Now().Add(15*time.Second)
            for {
                if _, err := os.Stat(path+".done"); err == nil { break }
                if time.Now().After(limit) { t.Fatal("panel did not finish") }
                time.Sleep(10*time.Millisecond)
            }
        case "unsaved":
            if err := os.Rename(path,path+".disabled"); err != nil { t.Fatal(err) }
        default:
            t.Fatal("old credential was submitted")
        }
        return jsonResp(200, `{"accessToken":"go-at","refreshToken":"go-rt","expiresIn":3600}`),nil
    })
    err = c.RefreshToken(a)
    wait, cached := RefreshBackoff(err)
    switch mode {
    case "429", "read-throttle":
        var ue *Error
        read := mode == "read-throttle"
        if !errors.As(err, &ue) || ue.Status != 429 || ue.Kind != ErrSoftRate ||
            cached != read || (read && calls!=0) || (!read && calls!=1) ||
            wait < 43100*time.Second || wait > 43201*time.Second {
            t.Fatalf("lost shared throttle, calls=%d cached=%v wait=%v: %v", calls,cached,wait,err)
        }
    case "503", "ambiguous":
        if calls!=1 || cached || wait<740*time.Second { t.Fatalf("lost server wait: %v",err) }
    case "hold":
        if calls!=1 || err!=nil { t.Fatalf("lost successful refresh: %v",err) }
    case "unsaved":
        if calls!=1 || !errors.Is(err,errRotationUnsaved) { t.Fatalf("lost RT guard: %v",err) }
        if err := os.Rename(path+".disabled",path); err!=nil { t.Fatal(err) }
    case "read-unsaved":
        if calls!=0 || !errors.Is(err,errRotationUnsaved) { t.Fatalf("retry after failed save: %v",err) }
    case "read-pending", "read-wait":
        if calls!=0 || !cached || wait<700*time.Second { t.Fatalf("missing shared wait: %v",err) }
    case "read-lock":
        if calls!=0 || !errors.Is(err,auth.ErrRefreshLockBusy) { t.Fatalf("missing lock: %v",err) }
    default:
        t.Fatal("unknown mode")
    }
}
'''


def run(source: Path, base: Path) -> None:
    if not (source / 'internal' / 'upstream' / 'refresh_wait.go').is_file():
        raise SystemExit('需要已验证并包含续期保护功能的配套网关源码')
    os.environ.update(WB_DATA_DIR=str(base / 'panel'), WB_AUTH_DIR=str(base / 'auth'),
                      WB_UPSTREAM_CONFIG=str(base / 'config.json'), WB_DB=str(base / 'panel' / 'db.sqlite'),
                      WB2API_BASE='http://127.0.0.1:1', GOWORK='off', GOPROXY='off', GOTOOLCHAIN='local',
                      WB_ADMIN_PASSWORD=os.urandom(16).hex())
    sys.path.insert(0, str(ROOT))
    import httpx
    from server.services import accountrisk, credits, filelock, renew, tencent

    virtual = source / 'internal' / 'upstream' / 'panel_interop_test.go'
    helper = base / virtual.name
    helper.write_text(GO_TEST, encoding='utf-8')
    overlay = base / 'overlay.json'
    overlay.write_text(json.dumps({'Replace': {str(virtual): str(helper)}}), encoding='utf-8')
    program = base / ('gateway.test.exe' if os.name == 'nt' else 'gateway.test')
    subprocess.run(['go', 'test', '-c', '-mod=readonly', '-overlay', str(overlay),
                    '-o', str(program), './internal/upstream'], check=True, cwd=source, timeout=240)

    raw = {'account': {'uid': 'account', 'enterpriseId': 'org'},
           'auth': {'realm': 'cn', 'accessToken': 'old-at', 'refreshToken': 'old-rt', 'expiresAt': 1}}
    args = [str(program), '-test.run=^TestPanelRefreshInterop$', '-test.timeout=25s']

    def go(mode, expected=0):
        code = subprocess.run(args, cwd=base, env={**os.environ, 'WB_INTEROP_FILE': str(path),
                                                  'WB_INTEROP_MODE': mode}, timeout=35).returncode
        if code != expected:
            raise AssertionError(f'{mode} exited with {code}')

    def panel(mode='no-send'):
        calls = []

        def send(request):
            calls.append(request.url.path)
            if mode == 'pending':
                raise asyncio.CancelledError
            if mode == '429':
                return httpx.Response(429, headers={'Retry-After': '43200'}, json={'code': 429})
            if mode == 'ambiguous':
                return httpx.Response(401, headers={'Retry-After': '741'}, json={})
            if mode == '503':
                return httpx.Response(503, headers={'Retry-After': '741'}, json={'code': 503})
            return httpx.Response(200, json={'accessToken': 'new-at', 'refreshToken': 'new-rt',
                                              'expiresIn': 3600})

        def client(_):
            return httpx.AsyncClient(transport=httpx.MockTransport(send))

        with mock.patch.object(tencent, '_account_http_client', client), \
                mock.patch.object(credits, 'credentials_changed'), \
                mock.patch.object(accountrisk, 'paused', return_value=False), \
                mock.patch.object(accountrisk, 'pause_refresh', return_value=False) as pause, \
                mock.patch.object(accountrisk, 'note_refresh_success'):
            try:
                result = asyncio.run(renew.refresh_and_save(path.name, path.parent,
                                                            renew._account_payload(raw, path.parent)))
            finally:
                if len(calls) != (0 if mode == 'no-send' else 1):
                    raise AssertionError(f'incorrect dispatch count for {mode}')
            assert pause.await_count == int(mode == '429')
            return result

    for scenario in ('panel-lock', 'gateway-lock', 'panel-503', 'gateway-503',
                     'panel-429', 'gateway-429', 'panel-ambiguous', 'gateway-ambiguous', 'panel-unsaved',
                     'gateway-unsaved', 'gateway-crash', 'panel-cancel'):
        path = base / scenario / 'workbuddy-shared.json'
        path.parent.mkdir()
        path.write_text(json.dumps(raw), encoding='utf-8')
        if scenario == 'panel-lock':
            with filelock.refresh_lock(path):
                go('read-lock')
        elif scenario == 'gateway-lock':
            with subprocess.Popen(args, cwd=base, env={**os.environ, 'WB_INTEROP_FILE': str(path),
                                                       'WB_INTEROP_MODE': 'hold'}) as process:
                limit = time.monotonic() + 10
                try:
                    while not Path(f'{path}.inflight').exists():
                        if time.monotonic() > limit or process.poll() is not None:
                            raise AssertionError('gateway did not start its refresh')
                        time.sleep(0.01)
                    assert panel()[2]['refresh_busy']
                finally:
                    Path(f'{path}.done').touch()
                assert process.wait(20) == 0
                ok, _, fields = panel()
                assert ok and fields['access_token'] == 'go-at' and fields['refresh_token'] == 'go-rt'
        elif scenario == 'panel-503':
            assert panel('503')[2]['refresh_wait'] == 741
            go('read-wait')
        elif scenario == 'gateway-503':
            go('503')
            assert 700 < panel()[2]['refresh_wait'] <= 742
        elif scenario == 'panel-429':
            assert panel('429')[2]['retry_after'] == 43200
            go('read-throttle')
        elif scenario == 'gateway-429':
            go('429')
            fields = panel()[2]
            assert fields['refresh_skipped'] and fields['refresh_throttled']
            assert 43100 < fields['retry_after'] <= 43201
        elif scenario == 'panel-ambiguous':
            assert panel('ambiguous')[2]['refresh_wait'] == 741
            go('read-wait')
        elif scenario == 'gateway-ambiguous':
            go('ambiguous')
            assert 700 < panel()[2]['refresh_wait'] <= 742
        elif scenario == 'panel-unsaved':
            with mock.patch.object(tencent, '_atomic_write_json', side_effect=OSError()):
                assert panel('unsaved')[2]['refresh_unsaved']
            go('read-unsaved')
        elif scenario == 'gateway-unsaved':
            go('unsaved')
            assert panel()[2]['refresh_unsaved']
        elif scenario == 'gateway-crash':
            go('crash', 27)
            assert 1700 < panel()[2]['refresh_wait'] <= 1801
        else:
            try:
                panel('pending')
            except asyncio.CancelledError:
                pass
            else:
                raise AssertionError('expected cancellation')
            go('read-pending')
        print(f'OK {scenario}')


if __name__ == '__main__':
    if len(sys.argv) != 2 or not __debug__:
        raise SystemExit('Usage: python dev/verify_refresh_interop.py /path/to/verified/workbuddy2api')
    with tempfile.TemporaryDirectory(prefix='wb-refresh-interop-') as tmp:
        run(Path(sys.argv[1]).resolve(), Path(tmp))
