//go:build !darwin

package amc

import (
	"context"
	"errors"
	"net"
)

func interfaceBoundDialContext(string) (func(ctx context.Context, network, addr string) (net.Conn, error), error) {
	return nil, errors.New("choosing an egress interface is only implemented on macOS")
}
