package amc

import (
	"context"
	"net"
	"syscall"
	"time"
)

// interfaceBoundDialContext dials out through one named network interface
// whatever the routing table's default route is, for example Wi-Fi while a
// VPN owns the default route.
func interfaceBoundDialContext(interfaceName string) (func(ctx context.Context, network, addr string) (net.Conn, error), error) {
	egress, err := net.InterfaceByName(interfaceName)
	if err != nil {
		return nil, err
	}
	dialer := &net.Dialer{
		Timeout:   30 * time.Second,
		KeepAlive: 30 * time.Second,
		Control: func(_, _ string, conn syscall.RawConn) error {
			var sockoptErr error
			if err := conn.Control(func(fd uintptr) {
				sockoptErr = syscall.SetsockoptInt(int(fd), syscall.IPPROTO_IP, syscall.IP_BOUND_IF, egress.Index)
			}); err != nil {
				return err
			}
			return sockoptErr
		},
	}
	// IPv4 only: the waiting room signs the caller's address into its token,
	// so every hop has to leave from the same address family.
	return func(ctx context.Context, _, addr string) (net.Conn, error) {
		return dialer.DialContext(ctx, "tcp4", addr)
	}, nil
}
