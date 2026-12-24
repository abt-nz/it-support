# Prepares the closed folder under Program Files for support_file_push without dest_path. Windows PowerShell 5.1, Full and
# Constrained Language Mode: cmdlets, core types and System32 programs only. protected_folder.py puts one line in front:
# $rn root name, $tn temporary folder name, $sn folder of the session, $live folders in use (all made by the relay).
# Out, ASCII: @@PF1@@ok|mode|Program Files|attributes|SDDL|root attributes|SDDL|folder attributes|SDDL@@
# or @@PF1@@fail|step|error id@@, then @@PF2@@removed folders@@. The relay judges the values; the script only stops early.
# The second line is empty only when nothing was removed. It is missing when the cleaning stopped, or lost the outcome of a
# folder, and has no removed folder to name.
$x="$env:SystemRoot\System32"; $lm=[string]$ExecutionContext.SessionState.LanguageMode
$want='^\d+\|O:(SY|BA)G:[^()|]+D:P[AIR]*\(A;OICI;FA;;;(SY|BA)\)\(A;OICI;FA;;;(SY|BA)\)$'
# attributes|SDDL; no SDDL for a link or a file
function Stat($p){
  $a=[int](Get-Item -LiteralPath $p -Force).Attributes; $s='-'
  if((($a -band 1024) -eq 0) -and (($a -band 16) -ne 0)){ $s=[string](Get-Acl -LiteralPath $p).Sddl }
  "$a|$s"
}
# full access for SYSTEM and Administrators only, nothing inherited, owner Administrators
function Shut($p){
  & "$x\icacls.exe" $p /inheritance:r /grant:r '*S-1-5-18:(OI)(CI)F' '*S-1-5-32-544:(OI)(CI)F' /q *>$null
  if($LASTEXITCODE -ne 0){ throw "icacls_rights_$LASTEXITCODE" }
  & "$x\icacls.exe" $p /setowner '*S-1-5-32-544' /q *>$null
  if($LASTEXITCODE -ne 0){ throw "icacls_owner_$LASTEXITCODE" }
}
$step='program_files'; $rs='-|-'; $ds='-|-'
try{
  $pf=[string](Get-ItemProperty -LiteralPath 'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion').ProgramFilesDir
  if($pf -cnotmatch '^[A-Za-z]:(\\[A-Za-z0-9 ()._-]{0,63}[A-Za-z0-9()_-]){1,4}$'){ throw 'unexpected_path' }
  $ps=Stat $pf; $r="$pf\$rn"; $d="$r\$sn"
  if($ps -cnotmatch '\|-$'){
    $step='root'
    if(-not (Test-Path -LiteralPath $r)){
      # the root is made and closed inside a closed folder, so it is closed from its first moment; the move fails when $r already exists
      $t="$pf\$tn"; $c="$t\$rn"
      $null=New-Item -ItemType Directory -Path $t
      try{ Shut $t; $null=New-Item -ItemType Directory -Path $c; Shut $c; Move-Item -LiteralPath $c -Destination $pf }
      catch{ if(-not (Test-Path -LiteralPath $r)){ throw } }
      finally{
        if(Test-Path -LiteralPath $c){ & "$x\cmd.exe" /d /c rd $c *>$null }
        & "$x\cmd.exe" /d /c rd $t *>$null
      }
    }
    $rs=Stat $r
    if($rs -cmatch $want){ $step='folder'; $null=New-Item -ItemType Directory -Path $d; Shut $d; $ds=Stat $d }
  }
  "@@PF1@@ok|$lm|$pf|$ps|$rs|$ds@@"
}catch{
  $ds='-|-'; $e=([string]$_.FullyQualifiedErrorId) -creplace '[^A-Za-z0-9_.,]','_'
  "@@PF1@@fail|$step|$e@@"
}
# cleaning, best effort: old folders of ended sessions; a folder in use cannot be renamed and stays; rd does not enter links
$gone=@(); $lost=$false
if($ds -cmatch $want){
  $old=(Get-Date).AddDays(-7); $stop=(Get-Date).AddSeconds(20)
  try{
    foreach($i in @(Get-ChildItem -LiteralPath $r -Directory -Force)){
      if(($gone.Count -ge 20) -or ((Get-Date) -gt $stop)){ break }
      $n=$i.Name; $b=$n -creplace '\.old$',''
      if(($b -cnotmatch '^u_[0-9a-f]{16}$') -or ($live -ccontains $b) -or ($i.CreationTime -gt $old) -or (([int]$i.Attributes -band 1024) -ne 0)){ continue }
      $del=$false
      try{
        if($n -ceq $b){ Rename-Item -LiteralPath "$r\$n" -NewName "$b.old" -ErrorAction Stop }
        $del=$true
        & "$x\cmd.exe" /d /c rd /s /q "$r\$b.old" *>$null
        if(-not (Test-Path -LiteralPath "$r\$b.old" -ErrorAction Stop)){ $gone+=$b }
      }catch{ if($del){ $lost=$true } }
    }
  }catch{ $lost=$true }
}
if((-not $lost) -or ($gone.Count -gt 0)){ "@@PF2@@$($gone -join ',')@@" }
