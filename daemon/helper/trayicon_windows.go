// SPDX-License-Identifier: AGPL-3.0-only
// Copyright (c) 2026 Andrei Shvechkov

//go:build windows

package helper

import (
	"image"
	"image/color"
	"image/draw"
	"syscall"
	"unicode/utf8"
	"unsafe"

	"github.com/lxn/walk"
	"github.com/lxn/win"
)

// trayIcon is the notification-area icon of the tray host. UI thread only. walk re-adds it by itself when
// Explorer restarts (its form window procedure handles TaskbarCreated and calls readdToTaskbar, which
// restores the icon, its visibility and its tooltip).
type trayIcon struct {
	ni      *walk.NotifyIcon
	owner   walk.Form
	items   []trayMenuItem
	normal  *walk.Icon
	unread  *walk.Icon
	isUnrd  bool
	tooltip string
}

// drawIcon paints a 32x32 round "support" badge; the unread variant adds a red dot.
func drawIcon(unread bool) image.Image {
	const n = 32
	img := image.NewRGBA(image.Rect(0, 0, n, n))
	blue := color.RGBA{R: 0x1f, G: 0x6f, B: 0xd1, A: 0xff}
	white := color.RGBA{R: 0xff, G: 0xff, B: 0xff, A: 0xff}
	disc := func(cx, cy, r float64, c color.RGBA) {
		for y := 0; y < n; y++ {
			for x := 0; x < n; x++ {
				dx, dy := float64(x)+0.5-cx, float64(y)+0.5-cy
				if dx*dx+dy*dy <= r*r {
					img.SetRGBA(x, y, c)
				}
			}
		}
	}
	disc(15.5, 15.5, 15, blue)
	// a speech-bubble hint: white bar of "text" lines
	draw.Draw(img, image.Rect(9, 11, 23, 13), &image.Uniform{white}, image.Point{}, draw.Src)
	draw.Draw(img, image.Rect(9, 16, 20, 18), &image.Uniform{white}, image.Point{}, draw.Src)
	if unread {
		disc(24.5, 7.5, 7, white)
		disc(24.5, 7.5, 5.5, color.RGBA{R: 0xe0, G: 0x2b, B: 0x20, A: 0xff})
	}
	return img
}

func newTrayIcon(form walk.Form, onToggle, onChat, onExit func(), texts *Texts) (*trayIcon, error) {
	ti := &trayIcon{}
	// fail frees what was made so far: a failed add is retried at logon, and each try must not leak icons.
	fail := func(err error) (*trayIcon, error) {
		if ti.ni != nil {
			_ = ti.ni.Dispose()
		}
		if ti.normal != nil {
			ti.normal.Dispose()
		}
		if ti.unread != nil {
			ti.unread.Dispose()
		}
		return nil, err
	}
	var err error
	if ti.normal, err = walk.NewIconFromImageForDPI(drawIcon(false), 96); err != nil {
		return fail(err)
	}
	if ti.unread, err = walk.NewIconFromImageForDPI(drawIcon(true), 96); err != nil {
		return fail(err)
	}
	if ti.ni, err = walk.NewNotifyIcon(form); err != nil {
		ti.ni = nil
		return fail(err)
	}
	if err := ti.ni.SetIcon(ti.normal); err != nil {
		return fail(err)
	}
	// The menu: "Chat with support" and "Exit" (the name is changed in the chat window). Exit ends the tray
	// host until the next logon (the service does not respawn it, PROTOCOL.md).
	// The menu is our own popup and NOT walk's ContextMenu: walk shows its menu on WM_RBUTTONUP and again on
	// the WM_CONTEXTMENU the shell sends for the same click, so the user saw it twice.
	ti.owner = form
	ti.items = []trayMenuItem{{texts.Chat.MenuChat, onChat}, {texts.Chat.MenuExit, onExit}}
	ti.ni.MouseDown().Attach(func(x, y int, button walk.MouseButton) {
		if button == walk.LeftButton {
			onToggle()
		}
	})
	ti.ni.MouseUp().Attach(func(x, y int, button walk.MouseButton) {
		if button == walk.RightButton {
			ti.showMenu()
		}
	})
	if err := ti.ni.SetVisible(true); err != nil {
		return fail(err)
	}
	return ti, nil
}

type trayMenuItem struct {
	text string
	f    func()
}

// showMenu shows the menu at the cursor and runs the chosen item. UI thread (the icon's mouse-up handler).
func (t *trayIcon) showMenu() {
	if t == nil || len(t.items) == 0 {
		return
	}
	h := win.CreatePopupMenu()
	if h == 0 {
		return
	}
	defer win.DestroyMenu(h)
	for i, it := range t.items {
		p, err := syscall.UTF16PtrFromString(it.text)
		if err != nil {
			continue
		}
		mi := win.MENUITEMINFO{FMask: win.MIIM_ID | win.MIIM_STRING | win.MIIM_FTYPE, FType: win.MFT_STRING, WID: uint32(i + 1), DwTypeData: p,
			Cch: uint32(len(syscall.StringToUTF16(it.text)) - 1)}
		mi.CbSize = uint32(unsafe.Sizeof(mi))
		win.InsertMenuItem(h, uint32(i), true, &mi)
	}
	owner := t.owner.Handle()
	var pt win.POINT
	win.GetCursorPos(&pt)
	win.SetForegroundWindow(owner) // else the menu does not close on a click elsewhere
	id := int(win.TrackPopupMenuEx(h, win.TPM_RETURNCMD|win.TPM_NONOTIFY|win.TPM_RIGHTBUTTON, pt.X, pt.Y, owner, nil))
	win.PostMessage(owner, win.WM_NULL, 0, 0)
	if id >= 1 && id <= len(t.items) {
		t.items[id-1].f()
	}
}

func (t *trayIcon) setUnread(u bool) {
	if t == nil || t.isUnrd == u {
		return
	}
	t.isUnrd = u
	if u {
		_ = t.ni.SetIcon(t.unread)
	} else {
		_ = t.ni.SetIcon(t.normal)
	}
}

func (t *trayIcon) setTooltip(s string) {
	if t == nil || s == t.tooltip {
		return
	}
	for utf8.RuneCountInString(s) > 120 {
		_, n := utf8.DecodeLastRuneInString(s)
		s = s[:len(s)-n]
	}
	t.tooltip = s
	_ = t.ni.SetToolTip(s)
}

// balloon shows one notification (never the message text).
func (t *trayIcon) balloon(title, text string) {
	if t != nil {
		_ = t.ni.ShowCustom(title, text, t.unread)
	}
}

func (t *trayIcon) dispose() {
	if t == nil {
		return
	}
	_ = t.ni.SetVisible(false)
	_ = t.ni.Dispose()
}
