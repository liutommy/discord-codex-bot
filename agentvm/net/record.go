package main

import (
	"encoding/json"
	"fmt"
	"os"
	"sync"
	"time"
)

// Event is one line of the connection record.
type Event struct {
	Time   time.Time `json:"time"`
	Member string    `json:"member"`
	Event  string    `json:"event"` // open, deny, fail, close or dns
	Proto  string    `json:"proto"`
	Dst    string    `json:"dst"`
	Detail string    `json:"detail,omitempty"`
	Sent   int64     `json:"sent,omitempty"`
	Recv   int64     `json:"received,omitempty"`
}

// Record appends events to a file and starts a new one when it is full, so that a VM which opens
// connections in a loop cannot fill the disk of the host.
type Record struct {
	member   string
	path     string
	maxBytes int64
	keep     int

	mu   sync.Mutex
	file *os.File
	size int64
}

func OpenRecord(path, member string, maxBytes int64, keep int) (*Record, error) {
	r := &Record{member: member, path: path, maxBytes: maxBytes, keep: keep}
	return r, r.open()
}

func (r *Record) open() error {
	file, err := os.OpenFile(r.path, os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0o600)
	if err != nil {
		return err
	}
	info, err := file.Stat()
	if err != nil {
		file.Close()
		return err
	}
	r.file, r.size = file, info.Size()
	return nil
}

func (r *Record) rotate() error {
	r.file.Close()
	if err := os.Remove(r.name(r.keep - 1)); err != nil && !os.IsNotExist(err) {
		return err
	}
	for i := r.keep - 1; i > 0; i-- {
		if err := os.Rename(r.name(i-1), r.name(i)); err != nil && !os.IsNotExist(err) {
			return err
		}
	}
	return r.open()
}

func (r *Record) name(i int) string {
	if i == 0 {
		return r.path
	}
	return fmt.Sprintf("%s.%d", r.path, i)
}

// Write stamps the event and appends it. It returns an error so that a connection which cannot be
// recorded is not made.
func (r *Record) Write(event Event) error {
	event.Time, event.Member = time.Now().UTC().Truncate(time.Millisecond), r.member
	line, err := json.Marshal(event)
	if err != nil {
		return err
	}
	line = append(line, '\n')
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.size+int64(len(line)) > r.maxBytes {
		if err := r.rotate(); err != nil {
			return err
		}
	}
	n, err := r.file.Write(line)
	r.size += int64(n)
	return err
}
