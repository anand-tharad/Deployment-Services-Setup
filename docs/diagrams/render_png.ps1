# Renders every docs/diagrams/*.svg to a 2x PNG with headless Edge (Windows).
#   python docs/diagrams/make_diagrams.py; powershell -File docs/diagrams/render_png.ps1
$d = $PSScriptRoot
$edge = "C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
Add-Type -AssemblyName System.Drawing
foreach ($svg in Get-ChildItem "$d\*.svg") {
  $prof = Join-Path $env:TEMP ("edgeprof_" + (Get-Random))
  $x = [xml](Get-Content $svg.FullName -Raw -Encoding UTF8)
  $png = [IO.Path]::ChangeExtension($svg.FullName, ".png")
  if (Test-Path $png) { Remove-Item $png -Confirm:$false }
  $args = @("--headless=new", "--disable-gpu", "--hide-scrollbars", "--no-first-run", "--user-data-dir=`"$prof`"",
            "--force-device-scale-factor=2", "--window-size=$($x.svg.width),$($x.svg.height)",
            "--screenshot=`"$png`"", ([Uri]$svg.FullName).AbsoluteUri)
  $p = Start-Process -FilePath $edge -ArgumentList $args -PassThru -WindowStyle Hidden
  $deadline = (Get-Date).AddSeconds(45)
  while (-not (Test-Path $png) -and (Get-Date) -lt $deadline) { Start-Sleep -Milliseconds 500 }
  Start-Sleep -Seconds 1
  # Edge can stay alive after writing the screenshot.
  if (-not $p.HasExited) { Stop-Process -Id $p.Id -Force -ErrorAction SilentlyContinue }
  if (Test-Path $png) { $img = [System.Drawing.Image]::FromFile($png); "$($svg.Name) -> $($img.Width)x$($img.Height)"; $img.Dispose() }
  else { "$($svg.Name) -> FAILED" }
}
