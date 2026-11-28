package main

import (
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/tls"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/pem"
	"fmt"
	"math/big"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"sync"
	"time"
)

// Each installation has its own CA. Only the public certificate may be
// exported; keys stay in the phone's private app storage with mode 0600.
func (s *Server) managementTLSConfig(hosts []string) (*tls.Config, error) {
	dir := filepath.Join(s.data, "admin", "tls")
	if err := os.MkdirAll(dir, 0700); err != nil {
		return nil, err
	}
	caPath, keyPath := filepath.Join(dir, "router-ca.crt"), filepath.Join(dir, "router-ca.key")
	caPEM, err := os.ReadFile(caPath)
	if os.IsNotExist(err) {
		// Never silently replace a trusted identity after partial file loss.
		if _, keyErr := os.Stat(keyPath); !os.IsNotExist(keyErr) {
			return nil, fmt.Errorf("CA certificate missing but key exists")
		}
		key, keyErr := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
		if keyErr != nil {
			return nil, keyErr
		}
		now := time.Now()
		serial, serialErr := certificateSerial()
		if serialErr != nil {
			return nil, serialErr
		}
		ca := &x509.Certificate{SerialNumber: serial, Subject: pkix.Name{CommonName: "OnePlus Router Local CA"}, NotBefore: now.Add(-time.Hour), NotAfter: now.AddDate(10, 0, 0), IsCA: true, BasicConstraintsValid: true, KeyUsage: x509.KeyUsageCertSign | x509.KeyUsageCRLSign}
		der, signErr := x509.CreateCertificate(rand.Reader, ca, ca, &key.PublicKey, key)
		if signErr != nil {
			return nil, signErr
		}
		keyDER, marshalErr := x509.MarshalECPrivateKey(key)
		if marshalErr != nil {
			return nil, marshalErr
		}
		if err := writePrivatePEM(keyPath, "EC PRIVATE KEY", keyDER); err != nil {
			return nil, err
		}
		if err := writePrivatePEM(caPath, "CERTIFICATE", der); err != nil {
			return nil, err
		}
		caPEM, err = os.ReadFile(caPath)
	}
	if err != nil {
		return nil, err
	}
	block, _ := pem.Decode(caPEM)
	if block == nil {
		return nil, fmt.Errorf("invalid router CA certificate")
	}
	ca, err := x509.ParseCertificate(block.Bytes)
	if err != nil {
		return nil, err
	}
	keyPEM, err := os.ReadFile(keyPath)
	if err != nil {
		return nil, err
	}
	keyBlock, _ := pem.Decode(keyPEM)
	if keyBlock == nil {
		return nil, fmt.Errorf("invalid router CA key")
	}
	key, err := x509.ParseECPrivateKey(keyBlock.Bytes)
	if err != nil {
		return nil, err
	}
	caPair, err := tls.X509KeyPair(caPEM, keyPEM)
	if err != nil || len(caPair.Certificate) == 0 || !ca.IsCA || !time.Now().Before(ca.NotAfter) {
		return nil, fmt.Errorf("invalid or expired router CA identity")
	}
	var mu sync.Mutex
	var certificate *tls.Certificate
	renew := func() error {
		now := time.Now()
		if certificate != nil && now.AddDate(0, 0, 7).Before(certificate.Leaf.NotAfter) {
			return nil
		}
		leafKey, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
		if err != nil {
			return err
		}
		serial, err := certificateSerial()
		if err != nil {
			return err
		}
		until := now.AddDate(0, 0, 90)
		if ca.NotAfter.Before(until) {
			until = ca.NotAfter
		}
		leaf := &x509.Certificate{SerialNumber: serial, Subject: pkix.Name{CommonName: "OnePlus Router Management"}, NotBefore: now.Add(-time.Hour), NotAfter: until, KeyUsage: x509.KeyUsageDigitalSignature, ExtKeyUsage: []x509.ExtKeyUsage{x509.ExtKeyUsageServerAuth}, BasicConstraintsValid: true}
		for _, host := range hosts {
			if ip := net.ParseIP(host); ip != nil {
				leaf.IPAddresses = append(leaf.IPAddresses, ip)
			} else {
				leaf.DNSNames = append(leaf.DNSNames, host)
			}
		}
		der, err := x509.CreateCertificate(rand.Reader, leaf, ca, &leafKey.PublicKey, key)
		if err != nil {
			return err
		}
		parsed, err := x509.ParseCertificate(der)
		if err != nil {
			return err
		}
		certificate = &tls.Certificate{Certificate: [][]byte{der, ca.Raw}, PrivateKey: leafKey, Leaf: parsed}
		return nil
	}
	if err := renew(); err != nil {
		return nil, err
	}
	return &tls.Config{MinVersion: tls.VersionTLS12, GetCertificate: func(_ *tls.ClientHelloInfo) (*tls.Certificate, error) {
		mu.Lock()
		defer mu.Unlock()
		if err := renew(); err != nil {
			return nil, err
		}
		return certificate, nil
	}}, nil
}

func certificateSerial() (*big.Int, error) {
	return rand.Int(rand.Reader, new(big.Int).Lsh(big.NewInt(1), 128))
}

func writePrivatePEM(path, kind string, der []byte) error {
	tmp := path + ".new"
	if err := os.WriteFile(tmp, pem.EncodeToMemory(&pem.Block{Type: kind, Bytes: der}), 0600); err != nil {
		return err
	}
	if err := os.Chmod(tmp, 0600); err != nil {
		return err
	}
	return os.Rename(tmp, path)
}

func (s *Server) managementCA(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodGet && r.Method != http.MethodHead {
		w.WriteHeader(405)
		return
	}
	w.Header().Set("Content-Type", "application/x-x509-ca-cert")
	w.Header().Set("Content-Disposition", `attachment; filename="oneplus-router-ca.crt"`)
	http.ServeFile(w, r, filepath.Join(s.data, "admin", "tls", "router-ca.crt"))
}
