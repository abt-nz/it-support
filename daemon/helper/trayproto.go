// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

package helper

import "github.com/abt-nz/it-support/daemon/core/requests"

// The tray host pipe messages (PROTOCOL.md "Service <-> tray host pipe") are defined once, in core/requests,
// where the service side routes them; the tray host uses the same types.
type (
	TrayHelloMsg     = requests.TrayHello
	TrayConfigMsg    = requests.TrayConfig
	TrayStateMsg     = requests.TrayState
	TrayExitMsg      = requests.TrayExit
	AccessNoticeMsg  = requests.AccessNotice
	ProfileSetMsg    = requests.ProfileSet
	ProfileResultMsg = requests.ProfileResult
	ChatOpenMsg      = requests.ChatOpen
	ChatSendMsg      = requests.ChatSend
	ChatAckMsg       = requests.ChatAck
	ChatThreadMsg    = requests.ChatThread
	ChatMsgMsg       = requests.ChatMsg
	ChatStateMsg     = requests.ChatState
)
