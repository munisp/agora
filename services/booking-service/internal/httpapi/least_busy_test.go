package httpapi

import (
	"testing"

	"github.com/google/uuid"
	"github.com/opendesk/booking-service/internal/store"
)

// The public context lists the least busy team member first; equal counts keep name order.
func TestOrderLeastBusy(t *testing.T) {
	a, e, f, m := uuid.New(), uuid.New(), uuid.New(), uuid.New()
	members := []store.TeamMember{{ID: a, Name: "Aisha Bello"}, {ID: e, Name: "Emeka Nwosu"},
		{ID: f, Name: "Funmilayo Adeyemi"}, {ID: m, Name: "Musa Ibrahim"}}
	orderLeastBusy(members, map[uuid.UUID]int{a: 3, e: 1, m: 1})
	got := []string{}
	for _, x := range members {
		got = append(got, x.Name)
	}
	want := []string{"Funmilayo Adeyemi", "Emeka Nwosu", "Musa Ibrahim", "Aisha Bello"}
	for i := range want {
		if got[i] != want[i] {
			t.Fatalf("order = %v, want %v", got, want)
		}
	}
}
