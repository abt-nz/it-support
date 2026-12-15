// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package quick

import (
	"encoding/hex"
	"testing"
)

// relayTrailerHex is what the relay's quick.build_trailer(enroll_url="https://support.example.com/support",
// ticket="Tk-_abc123XYZ", project_num="1901", operator="Алиса Админова") produces (Python, ensure_ascii=False,
// compact separators). server/tests/test_quick.py pins the same bytes, so the
// two sides cannot drift apart without one of the suites going red.
const relayTrailerHex = "7b2276223a312c22656e726f6c6c5f75726c223a2268747470733a2f2f737570706f72742e6578616d706c652e636f6d2f737570706f7274222c227469636b6574223a22546b2d5f61626331323358595a222c2270726f6a6563745f6e756d223a2231393031222c226f70657261746f72223a22d090d0bbd0b8d181d0b020d090d0b4d0bcd0b8d0bdd0bed0b2d0b0227d91000000414254514b310000"

func TestParsesTheTrailerTheRelayWrites(t *testing.T) {
	tail, err := hex.DecodeString(relayTrailerHex)
	if err != nil {
		t.Fatal(err)
	}
	got, err := parse(t, exe(tail))
	if err != nil || got == nil {
		t.Fatalf("relay trailer refused: %v, %v", got, err)
	}
	want := Trailer{EnrollURL: "https://support.example.com/support", Ticket: "Tk-_abc123XYZ", ProjectNum: "1901", Operator: "Алиса Админова"}
	if *got != want {
		t.Fatalf("got %+v want %+v", *got, want)
	}
}

func TestGoEncodeParsesLikeTheRelayVector(t *testing.T) {
	// Encode and the relay may order keys differently; what must hold is that both decode to the same Trailer.
	want := Trailer{EnrollURL: "https://support.example.com/support", Ticket: "Tk-_abc123XYZ", ProjectNum: "1901", Operator: "Алиса Админова"}
	enc, err := Encode(want)
	if err != nil {
		t.Fatal(err)
	}
	got, err := parse(t, exe(enc))
	if err != nil || got == nil || *got != want {
		t.Fatalf("round trip: %+v %v", got, err)
	}
}
