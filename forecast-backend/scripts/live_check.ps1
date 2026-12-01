# Live launch check: hits the deployed API like a visitor would and reports status, time and size of every public page.
# Run from anywhere:   powershell -ExecutionPolicy Bypass -File .\scripts\live_check.ps1
# Optional:            ... -Api https://forecast-backend-vfje.onrender.com -Web https://forecast-esports-stock-market.onrender.com
param(
  [string]$Api = "https://forecast-backend-vfje.onrender.com",
  [string]$Web = "https://forecast-esports-stock-market.onrender.com"
)
$ErrorActionPreference = "Continue"
$script:fails = 0
$script:warns = 0

function Hit([string]$url, [hashtable]$headers = @{}, [string]$method = "GET") {
  $sw = [Diagnostics.Stopwatch]::StartNew()
  try {
    $r = Invoke-WebRequest -Uri $url -Method $method -Headers $headers -UseBasicParsing -TimeoutSec 60
    $sw.Stop()
    return [pscustomobject]@{ Status = [int]$r.StatusCode; Ms = $sw.ElapsedMilliseconds; Bytes = $r.RawContentLength; Body = $r.Content; Headers = $r.Headers }
  } catch {
    $sw.Stop()
    $code = 0
    if ($_.Exception.Response) { $code = [int]$_.Exception.Response.StatusCode }
    return [pscustomobject]@{ Status = $code; Ms = $sw.ElapsedMilliseconds; Bytes = 0; Body = ""; Headers = @{} }
  }
}
function Row($name, $r, $okCodes = @(200), $slowMs = 2500) {
  $flag = "ok  "
  if ($okCodes -notcontains $r.Status) { $flag = "FAIL"; $script:fails++ }
  elseif ($r.Ms -gt $slowMs) { $flag = "SLOW"; $script:warns++ }
  "{0} {1,-46} {2,4} {3,6} ms {4,8:N0} B" -f $flag, $name, $r.Status, $r.Ms, $r.Bytes
}

"=== 1. Wake-up (first request after idle can take 30-60 s on the free plan) ==="
$h = Hit "$Api/health"
Row "/health (first hit)" $h @(200) 60000
if ($h.Status -eq 200) {
  $j = $h.Body | ConvertFrom-Json
  "    uptime_s=$($j.uptime_s) rss_mb=$($j.rss_mb) peak_mb=$($j.peak_mb) threads=$($j.threads)"
  if ($j.rss_mb -gt 420) { "    WARN memory is above 420 MB (free plan limit is 512 MB)"; $script:warns++ }
  if ($j.bots) { "    bots: ticks=$($j.bots.ticks) flow_trades=$($j.bots.flow_trades)  (flow diag: calls=$($j.bots.flow.calls) picks=$($j.bots.flow.picks) crashes=$($j.bots.flow.crashes))" }
  if ($j.db_pool) { "    db_pool: $($j.db_pool)" }
  if ($j.perf.slow_recent) { "    slow requests recently:"; $j.perf.slow_recent | Select-Object -Last 8 | ForEach-Object { "      $($_.s)s  $($_.path)  -> $($_.status)" } }
  if ($j.perf.by_total_time) { "    busiest endpoints (by total time):"; $j.perf.by_total_time | Select-Object -First 6 | ForEach-Object { "      n=$($_.n) avg=$($_.avg_s)s max=$($_.max_s)s  $($_.path)" } }
}

"`n=== 2. Public pages (each twice: cold cache, then warm) ==="
$paths = @(
  "/api/v1/markets/summary", "/api/v1/markets?page=1&page_size=50", "/api/v1/markets/benchmark",
  "/api/v1/leaderboard", "/api/v1/tournaments/calendar", "/api/v1/tournaments/announced",
  "/api/v1/tournaments/open-rounds", "/api/v1/seasons/current", "/api/v1/seasons"
)
foreach ($p in $paths) {
  $a = Hit "$Api$p"; Row "$p (1st)" $a
  $b = Hit "$Api$p"; Row "$p (2nd)" $b @(200) 1200
}

"`n=== 3. Player pages ==="
$m = Hit "$Api/api/v1/markets?page=1&page_size=5"
if ($m.Status -eq 200) {
  $items = ($m.Body | ConvertFrom-Json).items
  if ($items.Count -gt 0) {
    $playerId = $items[0].player_id
    if (-not $playerId) { $playerId = $items[0].id }
    foreach ($p in @("/api/v1/markets/$playerId", "/api/v1/markets/$playerId/book", "/api/v1/markets/$playerId/quote?side=buy&quantity=1", "/api/v1/markets/$playerId/price-history", "/api/v1/tournaments/players/$playerId/tournaments")) {
      Row $p.Replace($playerId, "{player}") (Hit "$Api$p") @(200) 2500
    }
  } else { "FAIL market list is empty"; $script:fails++ }
}

"`n=== 4. Tournament pages ==="
$t = Hit "$Api/api/v1/tournaments/calendar"
if ($t.Status -eq 200) {
  $rows = $t.Body | ConvertFrom-Json
  "    calendar has $($rows.Count) tournaments; phases: " + (($rows | Group-Object phase | ForEach-Object { "$($_.Name)=$($_.Count)" }) -join ", ")
  $done = $rows | Where-Object { $_.phase -eq "completed" } | Select-Object -First 1
  $live = $rows | Where-Object { $_.phase -eq "live" } | Select-Object -First 1
  foreach ($x in @($done, $live)) {
    if ($x) {
      $tid = $x.id
      foreach ($p in @("/api/v1/tournaments/$tid/teams?page=1&page_size=100", "/api/v1/tournaments/$tid/games", "/api/v1/tournaments/$tid/live-leaderboard")) {
        Row ("{0} [{1}]" -f $p.Replace($tid, "{t}"), $x.phase) (Hit "$Api$p") @(200) 4000
      }
    }
  }
}

"`n=== 5. Safety: things that must be refused ==="
Row "/api/v1/admin/users (no token) -> 401/403" (Hit "$Api/api/v1/admin/users") @(401, 403, 404, 405)
Row "/api/v1/wallet/me (no token) -> 401/403" (Hit "$Api/api/v1/wallet/me") @(401, 403)
Row "/api/v1/orders/me (no token) -> 401/403" (Hit "$Api/api/v1/orders/me") @(401, 403, 405)
Row "/api/v1/markets/not-a-uuid -> 422/404" (Hit "$Api/api/v1/markets/not-a-uuid") @(404, 422)
Row "/docs (should not be open in production?)" (Hit "$Api/docs") @(200, 404)

"`n=== 6. CORS: the website must be allowed to call the API ==="
$c = Hit "$Api/api/v1/markets/summary" @{ Origin = $Web }
$allow = $c.Headers["Access-Control-Allow-Origin"]
if ($allow -eq $Web -or $allow -eq "*") { "ok   Access-Control-Allow-Origin = $allow" } else { "FAIL Access-Control-Allow-Origin = '$allow' (expected $Web)"; $script:fails++ }
$bad = Hit "$Api/api/v1/markets/summary" @{ Origin = "https://evil.example" }
$allow2 = $bad.Headers["Access-Control-Allow-Origin"]
if ($allow2) { "WARN another origin is also allowed: $allow2"; $script:warns++ } else { "ok   other origins are not allowed" }

"`n=== 7. Website ==="
$w = Hit "$Web/"; Row "/ (home)" $w @(200) 3000
$w2 = Hit "$Web/some/deep/link"; Row "/some/deep/link (SPA rewrite)" $w2 @(200) 3000
if ($w.Body -match "src=""(/assets/[^""]+\.js)""") {
  $js = Hit "$Web$($Matches[1])"; Row "main JS bundle" $js @(200) 4000
  if ($js.Body -match "localhost:8000") { "FAIL the deployed site is still pointing at localhost:8000 (VITE_API_BASE_URL missing)"; $script:fails++ }
  elseif ($js.Body -match [regex]::Escape($Api)) { "ok   bundle points at $Api" }
  else { "WARN could not find the API address in the bundle (is VITE_API_BASE_URL set?)"; $script:warns++ }
}
foreach ($f in @("/robots.txt", "/sitemap.xml")) { Row $f (Hit "$Web$f") @(200, 404) }

"`n=== Summary ==="
"$($script:fails) failure(s), $($script:warns) warning(s)"
if ($script:fails -eq 0) { "All required checks passed." }
