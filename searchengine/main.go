// Command erp-zoekt searches a caller-authorized set of rows over local stdin.
// It has no network listener, database credentials or persistent index.
package main

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"math"
	"os"
	"slices"
	"strconv"
	"unicode/utf8"

	"github.com/sourcegraph/zoekt"
	"github.com/sourcegraph/zoekt/index"
	"github.com/sourcegraph/zoekt/query"
)

const (
	maxRequest       = 8 << 20
	maxDocuments     = 12000
	maxDocumentBytes = 4096
	maxTerms         = 12
)

type request struct {
	Docs  []string `json:"docs"`
	Terms []string `json:"terms"`
}

type matches struct {
	Hits []int `json:"hits"`
}

type failure struct {
	Error string `json:"error"`
}

var incomplete = errors.New("incomplete search")

// memoryIndex supplies the random-access view used by the Zoekt shard reader.
// Numeric document names are row offsets and never participate in search.
type memoryIndex []byte

func (m memoryIndex) Read(off, size uint32) ([]byte, error) {
	if uint64(off)+uint64(size) > uint64(len(m)) {
		return nil, io.ErrUnexpectedEOF
	}
	return m[off : off+size], nil
}
func (m memoryIndex) Size() (uint32, error) { return uint32(len(m)), nil }
func (m memoryIndex) Close()                {}
func (m memoryIndex) Name() string          { return "erp.zoekt" }

func newIndex(docs []string) (zoekt.Searcher, error) {
	builder, err := index.NewShardBuilder(&zoekt.Repository{Name: "erp"})
	if err != nil {
		return nil, err
	}
	for i, doc := range docs {
		// A fixed category and language skip code and binary detection. No
		// business row should be replaced by a skipped-file marker.
		if err := builder.Add(index.Document{
			Name: strconv.Itoa(i), Content: []byte(doc),
			Category: index.FileCategoryDefault, Language: "Text",
		}); err != nil {
			return nil, err
		}
	}
	var buf bytes.Buffer
	if err := builder.Write(&buf); err != nil {
		return nil, err
	}
	return index.NewSearcher(memoryIndex(buf.Bytes()))
}

// Keep just one snapshot. Compare every document in order, including duplicate
// rows, so additions, removals and permission changes invalidate the old index.
type engine struct {
	docs     []string
	searcher zoekt.Searcher
}

func (e *engine) clear() {
	if e.searcher != nil {
		e.searcher.Close()
	}
	*e = engine{}
}

func (e *engine) search(req request) ([]int, error) {
	if !slices.Equal(req.Docs, e.docs) {
		e.clear()
		if len(req.Docs) > 0 {
			shard, err := newIndex(req.Docs)
			if err != nil {
				return nil, err
			}
			e.searcher, e.docs = shard, req.Docs
		}
	}
	if len(req.Docs) == 0 {
		return []int{}, nil
	}
	// Never feed a user string into a parser or regular expression. Zoekt
	// automatically handles UTF-8 literals shorter than one trigram.
	var and query.And
	for _, term := range req.Terms {
		and.Children = append(and.Children, &query.Substring{Pattern: term, CaseSensitive: true, Content: true})
	}
	result, err := e.searcher.Search(context.Background(), &and, &zoekt.SearchOptions{
		ShardMaxMatchCount: math.MaxInt, TotalMaxMatchCount: math.MaxInt,
	})
	if err != nil {
		return nil, err
	}
	if result == nil || result.Crashes != 0 || result.ShardsSkipped != 0 || result.FilesSkipped != 0 || result.FileCount != len(result.Files) {
		return nil, incomplete
	}
	hits := make([]int, 0, len(result.Files))
	for _, match := range result.Files {
		n, err := strconv.Atoi(match.FileName)
		if err != nil || n < 0 || n >= len(req.Docs) {
			return nil, incomplete
		}
		hits = append(hits, n)
	}
	slices.Sort(hits)
	if len(slices.Compact(hits)) != len(hits) {
		return nil, incomplete
	}
	return hits, nil
}

func (e *engine) handle(line []byte) (reply any) {
	// Only fixed error codes leave this process. The caller can use its
	// database path on any error without exposing a row or term to logs.
	defer func() {
		if recover() != nil {
			*e = engine{}
			reply = failure{"search_failed"}
		}
	}()
	var req request
	if len(line) > maxRequest || !utf8.Valid(line) || json.Unmarshal(line, &req) != nil ||
		req.Docs == nil || len(req.Docs) > maxDocuments || len(req.Terms) == 0 || len(req.Terms) > maxTerms {
		return failure{"invalid_request"}
	}
	for _, v := range req.Docs {
		if len(v) > maxDocumentBytes {
			return failure{"invalid_document"}
		}
	}
	for _, v := range req.Terms {
		if v == "" || len(v) > maxDocumentBytes {
			return failure{"invalid_term"}
		}
	}
	hits, err := e.search(req)
	if err != nil {
		e.clear()
		return failure{"search_failed"}
	}
	return matches{hits}
}

func serve(in io.Reader, out io.Writer) error {
	var e engine
	defer e.clear()
	enc := json.NewEncoder(out)
	// Drain the remainder of oversized requests before accepting another
	// frame. Otherwise a fragment of that line could become the next query.
	r := bufio.NewReaderSize(in, 64<<10)
	var line []byte
	for {
		part, err := r.ReadSlice('\n')
		if err != nil && err != bufio.ErrBufferFull && err != io.EOF {
			return err
		}
		if len(line) <= maxRequest {
			line = append(line, part...)
		}
		if err == bufio.ErrBufferFull {
			continue
		}
		if len(line) > 0 {
			if err := enc.Encode(e.handle(bytes.TrimSuffix(line, []byte{'\n'}))); err != nil {
				return err
			}
		}
		if err == io.EOF {
			return nil
		}
		line = line[:0]
	}
}

func main() {
	if err := serve(os.Stdin, os.Stdout); err != nil {
		os.Exit(1)
	}
}
