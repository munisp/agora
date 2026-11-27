package store

// SPEC-W80 (B2 first_txn / B3 booking→lead conversion): completed-booking
// counts per contact. Lives in its own file because bookings.go is a
// BYTE-IDENTICAL invariant (W57) — no new methods may land there.

import (
	"context"
	"time"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5"
)

// CountCompletedBookingsForContact returns how many of the contact's
// bookings currently sit in status `completed`, tenant-scoped under RLS.
// Callers that run it right after a completion flip see the just-completed
// booking included — a result of exactly 1 means "first completion".
func (s *Store) CountCompletedBookingsForContact(ctx context.Context, tenantID, contactID uuid.UUID) (int, error) {
	var count int
	err := s.withTenant(ctx, tenantID, func(tx pgx.Tx) error {
		return tx.QueryRow(ctx,
			`SELECT COUNT(*) FROM bookings
			  WHERE tenant_id=$1 AND contact_id=$2 AND status=$3`,
			tenantID, contactID, StatusCompleted).Scan(&count)
	})
	return count, err
}

// UpcomingBookingCounts returns, per team member, how many active (not
// cancelled) bookings start in [from,to). Members with none are absent.
// Used to list the least busy member first in the public call/booking
// context, so bookings without a stated preference spread across the team
// instead of always landing on the alphabetically first member (2026-11-27).
func (s *Store) UpcomingBookingCounts(ctx context.Context, tenantID uuid.UUID, from, to time.Time) (map[uuid.UUID]int, error) {
	out := map[uuid.UUID]int{}
	err := s.withTenant(ctx, tenantID, func(tx pgx.Tx) error {
		rows, err := tx.Query(ctx,
			`SELECT team_member_id, COUNT(*) FROM bookings
			  WHERE tenant_id=$1 AND status NOT IN ('cancelled')
			    AND starts_at >= $2 AND starts_at < $3
			  GROUP BY team_member_id`, tenantID, from, to)
		if err != nil {
			return err
		}
		defer rows.Close()
		for rows.Next() {
			var id uuid.UUID
			var n int
			if err := rows.Scan(&id, &n); err != nil {
				return err
			}
			out[id] = n
		}
		return rows.Err()
	})
	return out, err
}
