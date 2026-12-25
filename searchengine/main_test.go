package main

import (
	"bytes"
	"encoding/json"
	"fmt"
	"math/rand/v2"
	"slices"
	"strings"
	"testing"
)

func mustFind(t testing.TB, e *engine, docs []string, terms ...string) []int {
	t.Helper()
	hits, err := e.search(request{Docs: docs, Terms: terms})
	if err != nil {
		t.Fatal(err)
	}
	return hits
}

func TestLiteralContent(t *testing.T) {
	var e engine
	defer e.clear()
	docs := []string{
		"冷冻牛肉（大号）\n包装：约20磅\nsku-a.1+?",
		"牛肉丸（小号）\n包装：约20磅\nsku-a.11",
		"冷冻牛肉（大号）\n包装：约20磅\nsku-a.1+?",
		"a.*b\n+? [] 牛 🥟",
		"only code | SO-000038",
		"",
	}
	cases := []struct {
		terms []string
		want  []int
	}{
		{[]string{"牛肉"}, []int{0, 1, 2}},
		{[]string{"牛"}, []int{0, 1, 2, 3}},
		{[]string{"牛肉", "大号"}, []int{0, 2}},
		{[]string{"牛肉", "牛肉", "sku-a.1+?"}, []int{0, 2}},
		{[]string{"sku", "牛肉丸", "大号"}, []int{}},
		{[]string{"a.*b"}, []int{3}},
		{[]string{"+?", "[]"}, []int{3}},
		{[]string{"🥟"}, []int{3}},
		{[]string{"sku-a.1", "小号）\n包装："}, []int{1}},
		{[]string{"SO-000038"}, []int{4}},
		{[]string{"so-000038"}, []int{}}, // normalized on the caller side
		{[]string{"5"}, []int{}},         // a file name alone must never match
	}
	for _, c := range cases {
		got := mustFind(t, &e, docs, c.terms...)
		if got == nil || !slices.Equal(got, c.want) {
			t.Fatalf("terms %q got %v, want %v", c.terms, got, c.want)
		}
		if e.searcher == nil {
			t.Fatal("no Zoekt searcher")
		}
	}
}

func TestNoStaleRows(t *testing.T) {
	var e engine
	defer e.clear()
	docs := []string{"a", "牛肉", "c"}
	mustFind(t, &e, docs, "牛肉")
	original := e.searcher
	mustFind(t, &e, slices.Clone(docs), "a")
	if original != e.searcher {
		t.Fatal("unnecessary rebuild")
	}
	if got := mustFind(t, &e, []string{"牛肉", "c", "a"}, "牛肉"); !slices.Equal(got, []int{0}) || original == e.searcher {
		t.Fatal("reordered rows", got)
	}
	if got := mustFind(t, &e, []string{"a", "c"}, "牛肉"); len(got) != 0 {
		t.Fatal("removed row", got)
	}
	if got := mustFind(t, &e, []string{"", ""}, "a"); len(got) != 0 {
		t.Fatal("empty strings", got)
	}
	if got := mustFind(t, &e, []string{}, "a"); got == nil || len(got) != 0 || e.searcher != nil {
		t.Fatal("empty snapshot", got)
	}
}

func TestNoTruncation(t *testing.T) {
	var e engine
	defer e.clear()
	docs := make([]string, maxDocuments)
	for i := range docs {
		docs[i] = strings.Repeat("纸杯盖\n", 10)
	}
	hits := mustFind(t, &e, docs, "纸杯盖")
	if len(hits) != maxDocuments {
		t.Fatalf("got %d of %d hits", len(hits), maxDocuments)
	}
	for i, n := range hits {
		if i != n {
			t.Fatalf("row %d got %d", i, n)
		}
	}
}

func TestUnicodeAgainstPlainContains(t *testing.T) {
	var e engine
	defer e.clear()
	r := rand.New(rand.NewPCG(151, 47))
	alphabet := []rune(" \n\t.盖#ｘa123€界同款🥟牛/肉×.台豚")
	docs := make([]string, 180)
	for i := range docs {
		runes := make([]rune, 8+r.IntN(120))
		for j := range runes {
			runes[j] = alphabet[r.IntN(len(alphabet))]
		}
		docs[i] = string(runes)
	}
	for range 250 {
		doc := []rune(docs[r.IntN(len(docs))])
		terms := make([]string, 1+r.IntN(3))
		for i := range terms {
			start := r.IntN(len(doc) - 6)
			terms[i] = string(doc[start : start+1+r.IntN(6)])
		}
		var want []int
		for i, d := range docs {
			if !slices.ContainsFunc(terms, func(term string) bool { return !strings.Contains(d, term) }) {
				want = append(want, i)
			}
		}
		if got := mustFind(t, &e, docs, terms...); !slices.Equal(got, want) {
			t.Fatalf("terms %q got %v, want %v", terms, got, want)
		}
	}
}

func TestFrames(t *testing.T) {
	data := strings.Join([]string{
		"{\"docs\":[],\"terms\":[\"ok\"]}",
		"bad",
		strings.Repeat(" ", maxRequest+1),
		"{\"docs\":[\"x\"],\"terms\":[\"\"]}",
		"{\"docs\":[\"private\"],\"terms\":[\"ok\"]}",
		"{\"docs\":[\"ok\"],\"terms\":[\"ok\"]}",
	}, "\n")
	var out bytes.Buffer
	if err := serve(strings.NewReader(data), &out); err != nil {
		t.Fatal(err)
	}
	if got := out.String(); got != "{\"hits\":[]}\n{\"error\":\"invalid_request\"}\n{\"error\":\"invalid_request\"}\n{\"error\":\"invalid_term\"}\n{\"hits\":[]}\n{\"hits\":[0]}\n" {
		t.Fatal(got)
	}
}

func TestBounds(t *testing.T) {
	var e engine
	defer e.clear()
	for _, req := range []request{
		{make([]string, maxDocuments+1), []string{"abc"}},
		{[]string{"a"}, make([]string, maxTerms+1)},
		{[]string{strings.Repeat("x", maxDocumentBytes+1)}, []string{"a"}},
		{[]string{}, nil},
	} {
		line, _ := json.Marshal(req)
		if _, ok := e.handle(line).(failure); !ok {
			t.Fatal("accepted invalid request")
		}
	}
}

func BenchmarkSearch(b *testing.B) {
	for _, size := range []int{500, 2000, 12000} {
		docs := make([]string, size)
		for i := range docs {
			docs[i] = fmt.Sprintf("食品包装\n袋装烘焙点心（%d只）\nsku-m-%05d\nb123456789", i, i)
		}
		for _, term := range []string{"sku-m-001", "烘焙"} {
			line, _ := json.Marshal(request{docs, []string{term}})
			b.Run(fmt.Sprintf("%d/%s", size, term), func(b *testing.B) {
				var e engine
				defer e.clear()
				e.handle(line)
				for b.Loop() {
					if _, ok := e.handle(line).(matches); !ok {
						b.Fatal("failed query")
					}
				}
			})
		}
		b.Run(fmt.Sprintf("%d/rebuild", size), func(b *testing.B) {
			var e engine
			for b.Loop() {
				mustFind(b, &e, docs, "烘焙点心")
				e.clear()
			}
		})
	}
}
