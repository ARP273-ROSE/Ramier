package main

import "encoding/hex"

func hexBrut(s string) ([]byte, error) { return hex.DecodeString(s) }
