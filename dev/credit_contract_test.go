// Loaded by dev/verify_credit_contract.py via go test -overlay.
package upstream

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"os"
	"testing"

	"workbuddy2api/internal/auth"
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
}
