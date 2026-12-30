// Loaded by dev/verify_credit_contract.py via go test -overlay.
package upstream

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"testing"
	"time"

	"workbuddy2api/internal/auth"
	"workbuddy2api/internal/pool"
)

func TestManagerCreditContract(t *testing.T) {
	raw, err := os.ReadFile(os.Getenv("WB_CREDIT_CONTRACT_CASES"))
	if err != nil {
		t.Fatal(err)
	}
	var cases []struct {
		Name, Body, Domain, Reason string
		Units                      int64
	}
	if err := json.Unmarshal(raw, &cases); err != nil || len(cases) == 0 {
		t.Fatalf("invalid credit fixtures: %v", err)
	}
	for _, tc := range cases {
		t.Run(tc.Name, func(t *testing.T) {
			calls := 0
			c := reserveTestClient(func(r *http.Request) (*http.Response, error) {
				calls++
				if r.URL.Hostname() != tc.Domain || r.URL.Path != resourceSummaryPath {
					t.Fatal("unexpected credit lookup")
				}
				return jsonResp(http.StatusOK, tc.Body), nil
			})
			c.ChatHTTP = c.HTTP // Keep both transports in memory even if a new lookup is added.
			a := &auth.Auth{UID: "sample", AccessToken: "synthetic", Domain: tc.Domain}
			ok, err := c.CheckCreditReserve(context.Background(), a, 50, "")
			if calls != 1 {
				t.Fatalf("credit lookups = %d, want 1", calls)
			}
			if tc.Reason != "" {
				if ok || !errors.Is(err, errReserveUnknown) || ReserveFailureReason(err) != tc.Reason {
					t.Fatalf("allow=%v err=%v reason=%q, want rejection %q", ok, err, ReserveFailureReason(err), tc.Reason)
				}
				return
			}
			if err != nil || ok != (tc.Units > 50*100_000_000) {
				t.Fatalf("allow=%v err=%v for %d units", ok, err, tc.Units)
			}
			var envelope struct{ Data json.RawMessage }
			if err := json.Unmarshal([]byte(tc.Body), &envelope); err != nil {
				t.Fatal(err)
			}
			if got, err := reserveSummaryBalance(envelope.Data, a.UID); err != nil || got != tc.Units {
				t.Fatalf("got %d units, %v, want %d", got, err, tc.Units)
			}
		})
	}
	t.Run("shared_balance", testSharedBalance)
}

func testSharedBalance(t *testing.T) {
	dir := t.TempDir()
	writeAccount := func(uid, token string) {
		t.Helper()
		body := fmt.Sprintf(`{"account":{"uid":%q},"auth":{"realm":"cn","accessToken":%q,"refreshToken":"synthetic-rt"}}`, uid, token)
		if err := os.WriteFile(filepath.Join(dir, "workbuddy-"+uid+".json"), []byte(body), 0600); err != nil {
			t.Fatal(err)
		}
	}
	for _, uid := range []string{"early", "later", "changed"} {
		writeAccount(uid, "synthetic-"+uid)
	}
	p := pool.New("")
	defer p.Close()
	p.SetExpiryPolicy(7*24*time.Hour, true)
	p.SetCreditFloor(100)
	p.StartAuthDirWatch(dir)() // 同步执行一次轮询并停止后台定时器。
	p.SetCredits("early", 89)
	p.SetCredits("later", 969)
	p.SetCredits("changed", 88)
	pick := func() string { return p.WeightedPickAmong([]string{"early", "later"}, "m") }
	if pick() != "later" {
		t.Fatal("initial floor not enforced")
	}
	cmd := exec.Command(os.Getenv("WB_CREDIT_PYTHON"), "-I", "-B", os.Getenv("WB_CREDIT_DRIVER"), "--publish-samples", dir)
	cmd.Env = append(os.Environ(), "WB_AUTH_DIR="+dir)
	if out, err := cmd.CombinedOutput(); err != nil {
		t.Fatalf("Python balance producer: %v\n%s", err, out)
	}
	writeAccount("changed", "synthetic-new-login")
	p.StartAuthDirWatch(dir)()
	if a := p.AuthByUID("changed"); a == nil || a.AccessTokenValue() != "synthetic-new-login" {
		t.Fatal("replacement login was not loaded")
	}
	check := func(early int64) {
		t.Helper()
		want := map[string]int64{"early": early, "later": 3284, "changed": 88}
		got := map[string]int64{}
		for _, row := range p.List() {
			got[row.UID] = row.Credits
		}
		if !maps.Equal(got, want) || pick() != "early" {
			t.Fatalf("expected earliest expiry and credits %v, got %v", want, got)
		}
	}
	check(4061)
	p.NoteMediaCost("early", "image", 2, 0)
	p.StartAuthDirWatch(dir)()
	check(4059)
}
