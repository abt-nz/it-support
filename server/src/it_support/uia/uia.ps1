# UIA helper of support_ui_find/act, of the field check of support_type/steps (check) and of the window check of support_click/steps
# (window). In: $uiaArgs=base64(UTF-8 JSON). Out: one line @@UIA@@<json>. find and act never read Value; check reads it only to compare it,
# and never prints it; window uses no UI Automation.
$Dpi="unaware"; $LM=[string]$ExecutionContext.SessionState.LanguageMode
# Emit ends with exit 0: [Environment]::Exit costs about 2 s more. It is kept only while the Invoke of act is still pending in its runspace
# (a modal dialog), which keeps the process alive (seen with a WPF dialog). The test reads $res, not $o: an error reported after that Invoke
# must end the same way
function Emit($o){ $j="@@UIA@@"+(ConvertTo-Json -InputObject $o -Compress -Depth 7); if($LM -ne "FullLanguage"){$j; exit 0}; try{[Console]::Out.WriteLine($j);[Console]::Out.Flush()}catch{$j}; if($res.pending){[Environment]::Exit(0)}; exit 0 }
function Rc($r){ if($r.IsEmpty){return $null}; @{x=[int]$r.X;y=[int]$r.Y;w=[int]$r.Width;h=[int]$r.Height} }
function Fin($h){
  $h["dpi"]=$Dpi; if($NR.page){$h["page"]=$NR.page}
  try{$h["desktop"]=Rc ($AE::RootElement.Current.BoundingRectangle)}catch{}
  #[find act activate
  # by window handle, the windows found at the click points (Pc): null for this program's own. The relay names those its covered parts point at
  if($OV.Count){$h["over"]=$OV}
  #]
  Emit $h
}
function Fail($code,$h){ if(-not $h){$h=@{}}; $h["ok"]=$false; $h["error"]=$code; Fin $h }
#[check
# check prints one fixed code and a runtime id: never an exception text, a name or a value (this Fail replaces the one above). It ends
# with exit 0: [Environment]::Exit costs about 2 s more
function Say($c,$i){ $j="@@UIA@@"+(ConvertTo-Json -Compress -InputObject @{ok=$true;code=$c;id=[string]$i}); try{[Console]::Out.WriteLine($j);[Console]::Out.Flush()}catch{Write-Output $j}; exit 0 }
function Fail($code,$h){ if($code -eq "uia_unavailable"){Say "unavailable"}; Say "failed" }
#]
#[window
# window prints one fixed code, and the process and the title of the window it saw: never an exception text. exit 0 as for check
function Say($c,$p,$t){ $j="@@UIA@@"+(ConvertTo-Json -Compress -InputObject @{ok=$true;code=$c;process=[string]$p;title=[string]$t}); try{[Console]::Out.WriteLine($j);[Console]::Out.Flush()}catch{Write-Output $j}; exit 0 }
function Fail($code,$h){ if($code -eq "uia_unavailable"){Say "unavailable"}; Say "failed" }
#]
try{
  if($LM -ne "FullLanguage"){ Fail "uia_unavailable" @{detail="language mode "+$LM} }
  $T0=[Diagnostics.Stopwatch]::StartNew()
  $a=[Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($uiaArgs))|ConvertFrom-Json
  #[find act activate check
  Add-Type -AssemblyName UIAutomationClient,UIAutomationTypes
  $AE=[Windows.Automation.AutomationElement]; $null=$AE::RootElement; $DL=[double]$a.timeout_s-3
  #]
}catch{ Fail "uia_unavailable" @{detail=$_.Exception.Message} }
#[check
# client-side providers: native controls (WinForms, Notepad) are only Panes without them. Registered after the first AutomationElement access
try{Add-Type -AssemblyName UIAutomationClientsideProviders;[Windows.Automation.ClientSettings]::RegisterClientSideProviders([UIAutomationClientsideProviders.UIAutomationClientSideProviders]::ClientSideProviderDescriptionTable)}catch{}
#]
#[find act
# the same for find and act, without the provider of the window frame (#nonclient): it adds a title bar with a second Close to every window
try{Add-Type -AssemblyName UIAutomationClientsideProviders;[Windows.Automation.ClientSettings]::RegisterClientSideProviders(([UIAutomationClientsideProviders.UIAutomationClientSideProviders]::ClientSideProviderDescriptionTable|?{$_.ClassName -ne "#nonclient"}))}catch{}
#]
try{
  #[find act
  Add-Type -Namespace Sup -Name Dpi -MemberDefinition '[DllImport("user32")] public static extern IntPtr SetThreadDpiAwarenessContext(IntPtr c); [DllImport("user32")] public static extern IntPtr GetForegroundWindow(); [DllImport("user32")] public static extern IntPtr GetAncestor(IntPtr h,uint f); [DllImport("user32")] public static extern IntPtr WindowFromPoint(long p);'
  $W32=[Sup.Dpi]
  #]
  #[activate
  Add-Type -Namespace Sup -Name Dpi -MemberDefinition '[DllImport("user32")] public static extern IntPtr SetThreadDpiAwarenessContext(IntPtr c); [DllImport("user32")] public static extern IntPtr GetForegroundWindow(); [DllImport("user32")] public static extern IntPtr GetAncestor(IntPtr h,uint f); [DllImport("user32")] public static extern IntPtr WindowFromPoint(long p); [DllImport("user32")] public static extern IntPtr GetLastActivePopup(IntPtr h); [DllImport("user32")] public static extern bool SetForegroundWindow(IntPtr h); [DllImport("user32")] public static extern bool ShowWindowAsync(IntPtr h,int c); [DllImport("user32")] public static extern bool IsIconic(IntPtr h); [DllImport("user32")] public static extern IntPtr GetWindow(IntPtr h,uint c);'
  $W32=[Sup.Dpi]
  #]
  #[check
  Add-Type -Namespace Sup -Name Dpi -MemberDefinition '[DllImport("user32.dll")] public static extern IntPtr SetThreadDpiAwarenessContext(IntPtr c); [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();'
  #]
  #[window
  Add-Type -Namespace Sup -Name Dpi -MemberDefinition '[DllImport("user32")] public static extern IntPtr SetThreadDpiAwarenessContext(IntPtr c); [DllImport("user32")] public static extern IntPtr GetForegroundWindow(); [DllImport("user32")] public static extern IntPtr GetShellWindow(); [DllImport("user32")] public static extern IntPtr GetAncestor(IntPtr h,uint f); [DllImport("user32")] public static extern IntPtr WindowFromPoint(long p); [DllImport("user32")] public static extern IntPtr GetWindow(IntPtr h,uint c); [DllImport("user32")] public static extern bool IsWindowVisible(IntPtr h); [DllImport("user32")] public static extern uint GetWindowThreadProcessId(IntPtr h,out uint p); [DllImport("user32",CharSet=CharSet.Unicode)] public static extern int GetWindowText(IntPtr h,System.Text.StringBuilder s,int n);'
  $W32=[Sup.Dpi]
  #]
  if([Sup.Dpi]::SetThreadDpiAwarenessContext([IntPtr](-4)) -ne [IntPtr]::Zero){$Dpi="per_monitor_v2"}
}catch{}
#[find act activate check
$TW=[Windows.Automation.TreeWalker]::ControlViewWalker; $NR=@{}
#]
# never @(NL): Windows PowerShell 5.1 throws on @() of a List[object] made by New-Object
function NL{ ,(New-Object Collections.Generic.List[object]) }
function N($s){ if($null -eq $s){return ""}; ([string]$s).ToLowerInvariant().Replace([string][char]0x451,[string][char]0x435).Replace("&","") }
function Tn($e){ ([string]$e.Current.ControlType.ProgrammaticName) -replace "^ControlType\.","" }
function Pat($e,$n){ try{$y=[type]("System.Windows.Automation."+$n+"Pattern"); return $e.GetCurrentPattern($y::Pattern)}catch{} }
#[check
function Idt($e){ ($e.GetRuntimeId() -join ".")+"/"+$e.Current.ProcessId }
# whether the click point lies outside the rectangle
function Miss($r){ $x=$a.x*$sf; $y=$a.y*$sf; $x -lt $r.X -or $y -lt $r.Y -or $x -ge $r.X+$r.Width -or $y -ge $r.Y+$r.Height }
# whether the Text pattern says that the text, or a part of it, can be edited (a mixed value: Firefox gives it for an editor with a part
# that cannot). Asks for that flag only, never for the text, and of the whole document, which needs no caret. Everything else is no: no
# pattern, read-only, a flag the provider does not support, an error. The try is needed: an error that leaves Foc keeps the answer of the
# pass before in the poll loop, at first no_info, and the text would be typed. ReferenceEquals, not -eq: that could take $true for mixed
function Ed($e){
  $y=[Windows.Automation.TextPattern]; $p=Pat $e "Text"; if(-not $p){return $false}
  try{$v=$p.DocumentRange.GetAttributeValue($y::IsReadOnlyAttribute)}catch{return $false}
  if($v -is [bool]){-not $v}else{[object]::ReferenceEquals($v,$y::MixedAttributeValue)}
}
# "field", "password", "password_unknown", "read_only", "not_a_text_field" (the last two only before typing), or why the focused element is
# not taken. Taken: in the foreground window, of a field's type, not a page, and before typing holding the click point (and named as asked),
# after it the same element as before. Before typing, a Document, Custom, Group or DataItem also needs a sign that its text can be edited.
# Reads no Value
function Foc($e){
  if(-not $e){return "no_info"}
  $c=$e.Current; $t=Tn $e
  # the foreground window is the element or any ancestor of it, not only the top one: UI Automation shows an owned window (a dialog, Save As)
  # as a child of its owner. Without a foreground window nothing is taken: most elements have the window handle 0
  $f=[Sup.Dpi]::GetForegroundWindow(); if($f -eq [IntPtr]::Zero){return "elsewhere"}
  $w=$e; $n=0; while($w -and $w -ne $AE::RootElement -and $n -lt 200 -and [IntPtr]$w.Current.NativeWindowHandle -ne $f){$w=$RV.GetParent($w);$n++}
  if(-not $w -or $w -eq $AE::RootElement -or $n -ge 200){return "elsewhere"}
  if($t -in "Window","Pane"){
    # no field to check, but before typing a click outside both the foreground window and the focused element (it may be in a popup the window
    # owns) is known to be elsewhere. Not known for a window without a size, nor on a PC without per-monitor awareness (the scale is a guess)
    if($a.when -eq "before" -and $Dpi -eq "per_monitor_v2"){ $r=$w.Current.BoundingRectangle; if($r.Width -gt 0 -and $r.Height -gt 0 -and (Miss $r) -and (Miss $c.BoundingRectangle)){return "elsewhere"} }
    return "no_info"
  }
  if($t -notin "Edit","ComboBox","Spinner","Document","Custom","Group","DataItem"){return "elsewhere"}
  # a page, not a field: Chromium names it RootWebArea, Firefox gives it a read-only Value
  if($t -eq "Document"){ if($c.AutomationId -eq "RootWebArea"){return "elsewhere"}; $v=Pat $e "Value"; if($v -and $v.Current.IsReadOnly){return "elsewhere"} }
  if($a.when -eq "before"){
    $r=$c.BoundingRectangle
    if($c.IsOffscreen -or $r.IsEmpty -or (Miss $r)){return "elsewhere"}
    if(($a.name -and -not (N $c.Name).Contains((N $a.name))) -or ($a.automation_id -and $c.AutomationId -cne $a.automation_id)){return "wrong_field"}
  }elseif($c.IsOffscreen -or (Idt $e) -cne $a.id){return "changed"}
  $p=$e.GetCurrentPropertyValue($AE::IsPasswordProperty,$true)
  if($p -is [bool] -and $p){return "password"}
  # these types are containers too (a message, a card, a grid cell), and a program may pass the keys pressed in one on to another field:
  # taken only with a sign that the text can be edited, a Value pattern (read-only: see below) or an editable Text pattern. Asked before
  # typing only: after it the element is the accepted one, and asking again could only turn a right answer into a wrong one (an editor may
  # turn mixed or read-only)
  if($a.when -eq "before" -and $t -in "Document","Custom","Group","DataItem" -and -not (Pat $e "Value") -and -not (Ed $e)){return "not_a_text_field"}
  if($p -isnot [bool]){return "password_unknown"}
  # typing cannot change it. Asks for the flag only, never the Value
  if($a.when -eq "before"){ $v=Pat $e "Value"; if($v -and $v.Current.IsReadOnly){return "read_only"} }
  "field"
}
#]
#[window
# the title as Windows keeps it. GetWindowText asks another program nothing, so it also reads the title of an elevated window and of one that
# hangs. Not the name of UI Automation, which gives a menu without a title a name
function Te($h){ $s=New-Object Text.StringBuilder 512; $null=$W32::GetWindowText($h,$s,512); $s.ToString() }
# lower case without & and without the U+200B that Edge writes into its title
function Nt($s){ (N $s) -replace "\u200b","" }
function Pd($h){ $q=[uint32]0; $null=$W32::GetWindowThreadProcessId($h,[ref]$q); $q }
function Nm($h){ try{[Diagnostics.Process]::GetProcessById([int](Pd $h)).ProcessName}catch{""} }
# yes: the window, or one that owns it, has the title. A window without a title (a menu, a list) whose owners do not have it counts as part of
# the first titled window of its process below it, but never one of the process of the desktop and the taskbar. own: a window of this program,
# whatever its title. none: no window
function Look($h){
  $z=[IntPtr]::Zero; if($h -eq $z){return "none"}
  $o=Nm $h; if($o -eq $a.own -or $o -like ($a.own+"-quick*")){return "own"}
  $x=$h; for($n=0;$x -ne $z -and $n -lt 20;$n++){ if((Nt (Te $x)).Contains($nw)){return "yes"}; $x=$W32::GetWindow($x,4) }
  $q=Pd $h; if((Te $h).Trim() -or $q -eq (Pd ($W32::GetShellWindow()))){return "no"}
  $x=$W32::GetWindow($h,2)
  for($n=0;$x -ne $z -and $n -lt 2000;$n++){
    if((Pd $x) -eq $q -and $W32::IsWindowVisible($x)){ $t=Nt (Te $x); if($t.Trim()){ if($t.Contains($nw)){return "yes"}; return "no" } }
    $x=$W32::GetWindow($x,2)
  }
  "no"
}
#]
#[find act activate
function St($v){ ([string]$v).ToLowerInvariant() }
# the owner at the top of a window (GA_ROOTOWNER): a dialog counts as the window it belongs to
function Ro($h){ $W32::GetAncestor([IntPtr]$h,3) }
function Fg{ $RW -ne [IntPtr]::Zero -and (Ro ($W32::GetForegroundWindow())) -eq $RW }
#]
#[find act
function Tog($e,$t){
  if($t -eq "RadioButton"){ $p=Pat $e "SelectionItem"; if($p){ if($p.Current.IsSelected){return "on"}else{return "off"} } }
  $p=Pat $e "Toggle"; if($p){ return St $p.Current.ToggleState }
}
# selected: item IsSelected; selection: Name of the container's selected items (null = the PC did not report). No Value
function Sel($e,$t,$h){
  $p=Pat $e "SelectionItem"; if($p -and $t -ne "RadioButton" -and $p.Current.IsSelected){$h["selected"]=$true}
  $p=Pat $e "Selection"; if($p){ $n=@(); try{ foreach($x in $p.Current.GetSelection()){ if($x.Current.Name){$n+=[string]$x.Current.Name}; if($n.Count -ge 5){break} } }catch{}; if($n.Count){$h["selection"]=($n -join "; ")}else{$h["selection"]=$null} }
}
#]
#[select invoke
# item state for the act result of select/invoke: radio on|off, item selected|not selected
function Ss($e,$t){
  $s=Tog $e $t; if($s){return $s}
  $p=Pat $e "SelectionItem"; if($p){ if($p.Current.IsSelected){"selected"}else{"not selected"} }
}
# nearest ancestor (<=4 up) with SelectionPattern: its name and selection
function Cs($e){
  $p=$TW.GetParent($e)
  for($i=0;$i -lt 4 -and $p;$i++){ if(Pat $p "Selection"){ $h=@{}; Sel $p "" $h; return @{name=[string]$p.Current.Name;sel=$h["selection"]} }; $p=$TW.GetParent($p) }
}
#]
#[find act
function EI($e){
  $c=$e.Current; $t=Tn $e; $pt=@()
  try{ foreach($x in $e.GetSupportedPatterns()){ $pt+=([string]$x.ProgrammaticName).Replace("PatternIdentifiers.Pattern","") } }catch{}
  $h=@{name=[string]$c.Name;type=$t;automation_id=[string]$c.AutomationId;"class"=[string]$c.ClassName;enabled=[bool]$c.IsEnabled;offscreen=[bool]$c.IsOffscreen;rect=(Rc $c.BoundingRectangle);patterns=$pt}
  try{$s=Tog $e $t; if($s){$h.toggle=$s}}catch{}
  if($pt -match "Selection"){ try{Sel $e $t $h}catch{} }
  Pc $h $c.ProcessId; $h
}
#]
#[find act activate
# cv: whether the window at the point the relay offers as click (the middle of the rectangle) is another program's. None when that cannot be
# told, and for a hidden element: its rectangle is not on the screen. $OV: by top window (GA_ROOT), what WI says of another program's, or null
# for this window (found by its handle: the frame of a Store app is a process they all share) and for the other windows of its program.
# by: the key of that window in $OV. $p: the process of the control (none for the window itself). A control of another process than its window
# under a window of that same process is in a popup of its own (a WebView2 menu, a Store app, a file picker), not covered
# POINT is 8 bytes by value: one long, x in the low half. The relay drops cv without per-monitor awareness and for a minimized window
function Pc($h,$p){ try{ $r=$h.rect; if($r -and -not $h.offscreen){
  $w=$W32::GetAncestor($W32::WindowFromPoint(([long]($r.y+($r.h -shr 1)) -shl 32) -bor ([long]($r.x+($r.w -shr 1)) -band 0xffffffffL)),2); $k="$w"
  if(-not $OV.ContainsKey($k)){ $o=WI ($AE::FromHandle($w)); if($o.pid -eq $wi.pid -and $o.process -ne "ApplicationFrameHost"){$o=$null}; $OV[$k]=$o }
  $h.cv=$OV[$k] -and ($p -eq $wi.pid -or $OV[$k].pid -ne $p); $h.by=$k
} }catch{} }
function WI($e){
  $c=$e.Current; $p=""; try{$p=[Diagnostics.Process]::GetProcessById($c.ProcessId).ProcessName}catch{}
  $s="normal"; $w=Pat $e "Window"; if($w){ try{$s=St $w.Current.WindowVisualState}catch{} }
  @{title=[string]$c.Name;process=$p;pid=[int]$c.ProcessId;rect=(Rc $c.BoundingRectangle);offscreen=[bool]$c.IsOffscreen;state=$s}
}
function Wins(){
  $o=NL
  $all=$AE::RootElement.FindAll("Children",[Windows.Automation.Condition]::TrueCondition)
  foreach($e in $all){ try{ if((Tn $e) -in "Window","Pane" -and $e.Current.Name){$o.Add($e)} }catch{} }
  ,$o
}
#]
#[find act
# DFS, ControlView: depth<=25, nodes<=3000, until $DL (timeout_s-3). A web document (RootWebArea) with content counts its depth from 0 and
# sets page. In Edge and Chrome popups and panes are such documents too: there it is the page only when it is not in a Window control inside
# this window (flyout, print dialog: $u) and the window title, or a part of it after " - ", starts with its name (else: side pane, DevTools).
# A document without a name, or named like either browser, does not count: the title ends with that name (.? = a U+200B as Edge writes it)
function Walk($root,$max){
  $nm=N $a.name; $ty=$a.control_type; $id=$a.automation_id
  $st=New-Object Collections.Stack; $st.Push(@($root,0,0,0))
  #]
  #[find
  $rm=@{}; $rh=$hn=0
  #]
  #[act
  $ol=1
  #]
  #[find act
  $hit=NL; $seen=New-Object Collections.Generic.List[string]; $n=0; $tr=$false; $pg=$false
  while($st.Count -gt 0){
    if($n -ge 3000 -or $T0.Elapsed.TotalSeconds -gt $DL){$tr=$true;break}
    $e,$d,$u,$an=$st.Pop(); $n++
    if($d -gt 0){
      try{
        $nn=[string]$e.Current.Name; $tn=Tn $e
        if($tn -eq "Window"){$u=1}
        if($tn -eq "Document" -and $e.Current.AutomationId -eq "RootWebArea" -and $TW.GetFirstChild($e)){
          $d=0; if($wi.process -notin "msedge","chrome" -or (-not $u -and $nn -notmatch "^(|Microsoft.? Edge|Google Chrome)$" -and (" - "+(N $root.Current.Name)).Contains(" - "+(N $nn)))){$pg=$true}
        }
        if($nn -and $seen.Count -lt 40){$seen.Add($nn)}
        $y=-not (($nm -and -not (N $nn).Contains($nm)) -or ($id -and $e.Current.AutomationId -cne $id)); $x=$y -and (-not $ty -or $tn -eq $ty)
  #]
  #[find
        # for an empty answer: the controls that only control_type took away, by type, and how many of them are hidden
        if($y -and -not $x -and -not $hit.Count){ $rm[$tn]++; if($e.Current.IsOffscreen){$rh++} }
        # a hidden control is counted, not listed; the walk goes on below it
        if($x -and $HF -and $e.Current.IsOffscreen){ $hn++; $x=$false }
  #]
  #[act
        # $an: how many hits are parents of this one; $ol: every hit so far lies below all the hits before it, on one line of parents, and
        # no part of the tree was left out by an error
        if($x){ if($an -ne $hit.Count){$ol=0}; $an++ }
  #]
  #[find act
        if($x){ $hit.Add($e); if($hit.Count -ge $max){ $tr=($st.Count -gt 0) -or $tr; break } }
      }catch{$ol=0; continue}
    }
    if($d -lt 25){
      $kids=NL
      try{ $k=$TW.GetFirstChild($e); while($k -and $kids.Count -lt 500){ $kids.Add($k); $k=$TW.GetNextSibling($k) }; if($k){$tr=$true} }catch{$ol=0}
      for($i=$kids.Count-1;$i -ge 0;$i--){ $st.Push(@($kids[$i],($d+1),$u,$an)) }
    }else{ try{ if($TW.GetFirstChild($e)){$tr=$true} }catch{} }
  }
  #]
  #[find
  @{hit=$hit;truncated=$tr;n=$n;page=$pg;rm=$rm;rh=$rh;hn=$hn}
  #]
  #[act
  @{hit=$hit;seen=$seen;truncated=$tr;n=$n;page=$pg;line=$ol -and -not $tr}
  #]
  #[find act
}
# Chromium / Electron: the first query switches the page's tree on, it comes a little later. While no page has content: wait 0.3 s and walk again
# (a new element of the window, at most 6 s, within $DL); then until a walk sees no more than the one before. An error ends the wait, the last
# good walk is the answer. Only reads: act acts after this
function Page($max){
  $r=Walk $win $max
  try{
    if($win.Current.ClassName -like "Chrome_WidgetWin_*"){
      $q=[Math]::Min($T0.Elapsed.TotalSeconds+6,$DL); $l=0
      try{ while(-not $r.truncated -and $wi.state -ne "minimized" -and (-not $r.page -or ($l -and $r.n -gt $l)) -and $T0.Elapsed.TotalSeconds -lt $q){
        $l=$r.n; sleep -m 300
        $y=Walk ($AE::FromHandle([IntPtr]$win.Current.NativeWindowHandle)) $max
  #]
  #[find
        # hidden controls count too: the page may only have hidden some. A list cut because it is full is not one with fewer hits
        if($y.truncated -and (-not $y.page -or ($y.hit.Count -lt $max -and $y.hit.Count+$y.hn -lt $r.hit.Count+$r.hn))){break}
  #]
  #[act
        if($y.truncated -and (-not $y.page -or $y.hit.Count -lt $r.hit.Count)){break}
  #]
  #[find act
        $r=$y
      } }catch{}
      if($r.page){ if($l){$NR.page="woken"} }elseif(-not $r.truncated){$NR.page="not_visible"; $r.line=0}
    }
  }catch{}
  $r
}
#]
try{
  #[find
  $op=[string]$a.op; $lim=[int]$a.limit
  if($op -eq "find" -and -not $a.window){
    $ws=Wins; $out=@(); $tr=$false
    foreach($e in $ws){ if($out.Count -ge $lim){$tr=$true;break}; try{$out+=,(WI $e)}catch{} }
    Fin @{ok=$true;op=$op;windows=@($out);truncated=$tr}
  }
  #]
  #[find act activate
  # title substring; exact wins
  $nw=N $a.window; $m=@()
  foreach($e in (Wins)){ try{ if((N $e.Current.Name).Contains($nw)){$m+=$e} }catch{} }
  if($m.Count -gt 1){ $x=@($m|?{(N $_.Current.Name) -eq $nw}); if($x.Count -eq 1){$m=$x} }
  if($m.Count -eq 0){ Fail "window_not_found" @{titles=@(foreach($e in (Wins)){[string]$e.Current.Name})} }
  if($m.Count -gt 1){ Fail "window_ambiguous" @{candidates=@($m|select -First 10|%{WI $_})} }
  $win=$m[0]; $wi=WI $win; $OV=@{}; $x=$win.Current.NativeWindowHandle; $OV["$x"]=$null
  try{ $RW=Ro $x; $wi.foreground=Fg }catch{}; Pc $wi
  # without a child: elevated when its process cannot be opened
  try{$kid=$TW.GetFirstChild($win)}catch{}
  if(-not $kid){ try{$null=[Diagnostics.Process]::GetProcessById($wi.pid).Handle}catch{ Fail "elevated_window" @{window=$wi} } }
  #]
  #[find
  if($op -eq "find"){
    # $HF: hidden controls are only counted. Not with a name or an id, and not in a minimized window, where nothing is on the screen
    $HF=-not ($a.hidden -or $a.name -or $a.automation_id) -and $wi.state -ne "minimized"
    $r=Page $lim; $els=@(); foreach($e in $r.hit){ if($T0.Elapsed.TotalSeconds -gt $DL+9){$r.truncated=$true;break}; try{$els+=,(EI $e)}catch{} }
    $h=@{ok=$true;op=$op;window=$wi;elements=@($els);truncated=$r.truncated;hidden=$r.hn}; if(-not $r.hit.Count){$h.removed=$r.rm;$h.removed_hidden=$r.rh}; Fin $h
  }
  #]
  # Can: whether a control supports the action (focus: can take the keyboard focus)
  #[invoke
  function Can($e){ Pat $e "Invoke" }
  #]
  #[toggle
  function Can($e){ Tog $e (Tn $e) }
  #]
  #[select
  function Can($e){ Pat $e "SelectionItem" }
  #]
  #[expand
  function Can($e){ Pat $e "ExpandCollapse" }
  #]
  #[focus
  function Can($e){ $e.Current.IsKeyboardFocusable }
  #]
  #[act
  function Fe($c,$d){ $h=@{window=$wi;element=$ei}; if($d){$h.detail=$d}; Fail $c $h }
  $r=Page 51
  if($r.hit.Count -eq 0){
    Fail "element_not_found" @{window=$wi;near=@($r.seen);truncated=$r.truncated}
  }
  $ix=$a.index; $pk=$null
  # all matches one inside the other, seen to the end of the walk, and only one of them can do the action: that one
  if($null -eq $ix -and $r.line){ $y=@(0..($r.hit.Count-1)|?{try{Can $r.hit[$_]}catch{}}); if($y.Count -eq 1){ $ix=$y[0]; $pk=@{index=$ix;of=$r.hit.Count} } }
  if($null -eq $ix){
    if($r.hit.Count -gt 1){ Fail "element_ambiguous" @{window=$wi;candidates=@(for($i=0;$i -lt 10 -and $i -lt $r.hit.Count;$i++){ try{ $h=EI $r.hit[$i]; $h.index=$i; $h }catch{} })} }
    $ix=0
  }
  if([int]$ix -ge $r.hit.Count){ Fail "element_not_found" @{window=$wi;detail="index out of range"} }
  $el=$r.hit[[int]$ix]; $ei=EI $el; $ei.picked=$pk; $t=$ei.type; $act=$a.action
  $res=@{ok=$true;window=$wi;element=$ei}
  if(-not $ei.enabled){ Fe "not_enabled" }
  #]
  #[select invoke
  # a read of the item / container that throws sets $NR: changed_note not_read (the action ran, its effect was not read)
  try{$sb=Ss $el $t}catch{$NR.x=1}; try{ if($ei.patterns -contains "SelectionItem"){$cb=Cs $el} }catch{$NR.x=1}
  #]
  #[act
  try{
    switch($act){
  #]
  #[invoke
      "invoke"{
        $p=Pat $el "Invoke"; if(-not $p){ Fe "no_pattern" }
        # run aside: Invoke blocks on a modal
        $ps=[powershell]::Create(); $null=$ps.AddScript('param($p) $p.Invoke()').AddArgument($p); $hd=$ps.BeginInvoke()
        if($hd.AsyncWaitHandle.WaitOne(1500)){ $null=$ps.EndInvoke($hd) }else{ $res.pending=$true }
      }
  #]
  #[toggle
      "toggle"{
        $b=Tog $el $t; if(-not $b){ Fe "no_pattern" }
        $res.before=$b; $af=$b; $want=$a.state
        if($b -ne $want){
          $p=Pat $el "Toggle"
          if($p){ for($i=0;$i -lt 2 -and $af -ne $want -and -not $NR.x;$i++){ $p.Toggle(); sleep -m 120; try{$af=Tog $el $t}catch{$NR.x=1;$af=$null} } }
          elseif($t -eq "RadioButton" -and $want -eq "on"){ (Pat $el "SelectionItem").Select(); sleep -m 120; try{$af=Tog $el $t}catch{$NR.x=1;$af=$null} }
          else{ Fe "no_pattern" ("cannot switch this control "+$want) }
        }
        $res.after=$af
        if($af -ne $want -and -not $NR.x){ Fail "toggle_failed" @{window=$wi;element=$ei;before=$b;after=$af} }
      }
  #]
  #[select
      "select"{
        $p=Pat $el "SelectionItem"; if(-not $p){ Fe "no_pattern" }
        $p.Select(); sleep -m 100; try{$res.after=$(if($p.Current.IsSelected){"on"}else{"off"})}catch{$NR.x=1}
      }
  #]
  #[expand
      {$_ -in "expand","collapse"}{
        $p=Pat $el "ExpandCollapse"; if(-not $p){ Fe "no_pattern" }
        $res.before=St $p.Current.ExpandCollapseState
        if($act -eq "expand"){$p.Expand()}else{$p.Collapse()}
        sleep -m 100; try{$res.after=St $p.Current.ExpandCollapseState}catch{$NR.x=1}
      }
  #]
  #[focus
      "focus"{ try{$el.SetFocus()}catch{ Fe "no_pattern" "not focusable" } }
  #]
  #[act
    }
  }catch{
    if($_.Exception.GetType().Name -eq "ElementNotEnabledException"){ Fe "not_enabled" }
    Fe "act_failed" $_.Exception.Message
  }
  #]
  #[select invoke
  if(-not $res["pending"]){
    sleep -m 100
    try{$res["state"]=@{b=$sb;a=(Ss $el $t)}}catch{$NR.x=1}
    if($cb){ try{ $ca=Cs $el; if($ca){$res["container"]=@{name=$cb.name;b=$cb.sel;a=$ca.sel}} }catch{$NR.x=1} }
  }
  #]
  #[act
  if($NR.x){$res["changed_note"]="not_read"}
  Fin $res
  #]
  #[activate
  # the window to the front: restored only when it is minimized, then asked for the foreground; only when that did not help it is minimized and
  # restored. Each time the foreground window is read back. ShowWindowAsync: a window that hangs does not block it.
  # $hw is the window itself, not its owner: some programs have a hidden one that all their windows share, so another window of the same
  # root owner (Fg) may be in front. Own: the window itself, its active popup or a dialog it owns is. A disabled window has a modal dialog open,
  # which need not be its own (a hidden owner, a dialog of a dialog): there the root owner is enough
  function Wt($c){ for($i=0;$i -lt 20;$i++){ if(& $c){return $true}; sleep -m 50 }; $false }
  function Own{ $f=$W32::GetForegroundWindow(); $f -eq $hw -or $f -eq $W32::GetLastActivePopup($hw) -or $W32::GetWindow($f,4) -eq $hw -or (-not $win.Current.IsEnabled -and (Fg)) }
  # the root owner is enough only when nothing of it was in front before the call
  function Up{ $was=Fg; $null=$W32::SetForegroundWindow($W32::GetLastActivePopup($hw)); Wt {(Own) -or (-not $was -and (Fg))} }
  function Back{ $null=$W32::ShowWindowAsync($hw,9); $null=Wt {-not $W32::IsIconic($hw)} }
  $hw=[IntPtr]$win.Current.NativeWindowHandle; $how="already"; $had=Fg
  if($W32::IsIconic($hw)){ $how="restored"; Back }
  $up=Own; if(-not $up){ if($how -eq "already"){$how="raised"}; $up=Up }
  if(-not $up){ $how="minimized_and_restored"; $null=$W32::ShowWindowAsync($hw,6); $null=Wt {$W32::IsIconic($hw)}; Back; $up=Up }
  # read once more after a moment: the foreground, the state and the place as they stay. When something of its root owner was in front before the
  # call, only Own will do: another window of that owner may have taken the foreground back
  sleep -m 200; $up=((Own) -or ($up -and -not $had)) -and (Fg) -and -not $W32::IsIconic($hw); try{$wi=WI $win}catch{}; $wi.foreground=$up; $OV=@{"$hw"=$null}; Pc $wi
  if(-not $up){ Fail "activate_failed" @{window=$wi} }
  Fin @{ok=$true;window=$wi;how=$how}
  #]
  #[window
  if(-not $W32){Say "unavailable"}
  $nw=Nt $a.window; if(-not $nw){Say "failed"}
  if($a.when -eq "point"){
    # the point is in the pixels of the screen: without per-monitor awareness this process would look at another one
    if($Dpi -ne "per_monitor_v2"){Say "no_scale"}
    $h=$W32::GetAncestor($W32::WindowFromPoint(([long]$a.y -shl 32) -bor ([long]$a.x -band 0xffffffffL)),2); $c=Look $h
  }else{
    # until the window is in front. Every pass reads the title anew. An error in a pass counts as no answer of that pass
    $TC=[Diagnostics.Stopwatch]::StartNew()
    while($true){
      $c="failed"; try{ $h=$W32::GetForegroundWindow(); $c=Look $h }catch{}
      if($c -eq "yes" -or $TC.Elapsed.TotalSeconds -ge [double]$a.wait){break}
      sleep -m 150
    }
  }
  if($c -eq "no"){ Say $c (Nm $h) (Te $h) }; Say $c
  #]
  #[check
  $RV=[Windows.Automation.TreeWalker]::RawViewWalker; $TC=[Diagnostics.Stopwatch]::StartNew()
  # a PC that could not become DPI aware: the click point in the coordinates this script sees
  $sf=1.0; if($Dpi -ne "per_monitor_v2" -and $a.vw){ $sf=$AE::RootElement.Current.BoundingRectangle.Width/[double]$a.vw }
  if($a.when -eq "before"){
    # polled: the focus may arrive a moment after the click. A pass that fails keeps the answer of the pass before it
    $c="no_info"
    do{
      try{ $e=$AE::FocusedElement; $c=Foc $e; if($c -in "field","password","password_unknown"){ Say $c (Idt $e) } }catch{}
      sleep -m 100
    }while($TC.Elapsed.TotalSeconds -lt [double]$a.wait)
    Say $c
  }
  # after typing. The only read of a Value: of the same element, after Foc said "field" in the same pass. It is compared as a salted slow
  # hash, without white space, and polled until it matches
  $last=$null
  do{
    $c="failed"
    try{
      $e=$AE::FocusedElement; $c=Foc $e
      if($c -eq "field"){
        # a read-only value does not take the text: comparing it would only tell whether it already held that text
        $p=Pat $e "Value"; if(-not $p -or $p.Current.IsReadOnly -or (Tn $e) -eq "Document"){Say "no_value"}
        $c="no"; $s=[regex]::Replace([string]$p.Current.Value,$a.spaces,"")
        if($s -cne $last){
          $last=$s
          if($s.Length -and $s.Length -le 8192){
            $dk=New-Object Security.Cryptography.Rfc2898DeriveBytes([Text.Encoding]::UTF8.GetBytes($s),[Convert]::FromBase64String($a.salt),[int]$a.rounds)
            if([Convert]::ToBase64String($dk.GetBytes(20)) -ceq $a.hash){Say "yes"}
          }
        }
      }elseif($c -in "password","password_unknown"){Say $c}
    }catch{$c="failed"}
    sleep -m 150
  }while($TC.Elapsed.TotalSeconds -lt [double]$a.wait)
  Say $c
  #]
}catch{ Fail "uia_failed" @{detail=$_.Exception.Message} }
