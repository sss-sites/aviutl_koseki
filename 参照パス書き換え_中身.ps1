# 参照パス書き換え.bat の中身（PowerShell）。bat には base64 で埋め込まれる。
# 専用フォルダを移した後に実行すると、.aup / .aup2 内の参照パスのルートを現在の場所へ書き換える。
$ErrorActionPreference = 'Stop'
$dir = $env:AUP_RESCUE_DIR.TrimEnd('\')
$latin1 = [Text.Encoding]::GetEncoding(28591)
$sjis = [Text.Encoding]::GetEncoding(932)
$newRoot = $latin1.GetString($sjis.GetBytes($dir))

function Get-Enclosing($text, $start, $end) {
    $s = $start
    while ($s -gt 0 -and ($start - $s) -lt 320) {
        $c = [int]$text[$s - 1]
        if (-not (($c -ge 0x20 -and $c -le 0x7E) -or $c -ge 0x80)) { break }
        $s--
    }
    $e = $end
    while ($e -lt $text.Length -and ($e - $end) -lt 320) {
        $c = [int]$text[$e]
        if (-not (($c -ge 0x20 -and $c -le 0x7E) -or $c -ge 0x80)) { break }
        $e++
    }
    $nul = 0
    while (($e + $nul) -lt $text.Length -and [int]$text[$e + $nul] -eq 0) { $nul++ }
    $cap = [Math]::Min(($e - $s) + $nul, 256)
    $cap = [Math]::Max($cap, ($e - $s) + 1)
    $cap = [Math]::Min($cap, $text.Length - $s)
    return @($s, $e, $cap)
}

$aups = @(Get-ChildItem -LiteralPath $dir -File | Where-Object { $_.Extension -in '.aup', '.aup2' })
if ($aups.Count -eq 0) {
    Write-Host 'このフォルダに .aup / .aup2 が見つからない。'
    exit 1
}
foreach ($aup in $aups) {
    if ($aup.Extension -ieq '.aup2') {
        $utf8 = New-Object Text.UTF8Encoding($false)
        $text2 = [IO.File]::ReadAllText($aup.FullName, [Text.Encoding]::UTF8)
        $topFolders2 = @('ダウンロード', 'ピクチャ', 'デスクトップ', 'ドキュメント', 'ビデオ', 'ミュージック')
        $roots2 = @{}
        foreach ($top in $topFolders2) {
            $pattern = '([A-Za-z]:\\[^"\r\n;=]*?)\\' + [regex]::Escape($top) + '\\'
            foreach ($m in [regex]::Matches($text2, $pattern)) {
                $roots2[$m.Groups[1].Value] = $true
            }
            $patternEsc = '([A-Za-z]:\\\\[^"\r\n;=]*?)\\\\' + [regex]::Escape($top) + '\\\\'
            foreach ($m in [regex]::Matches($text2, $patternEsc)) {
                $roots2[$m.Groups[1].Value.Replace('\\', '\')] = $true
            }
        }
        $targets2 = @($roots2.Keys | Where-Object {
            -not $_.Equals($dir, [StringComparison]::OrdinalIgnoreCase) })
        if ($targets2.Count -eq 0) {
            Write-Host "$($aup.Name): 参照パスは現在の場所と一致している。書き換え不要。"
            continue
        }
        foreach ($old in $targets2) {
            $text2 = $text2.Replace($old, $dir)
            $text2 = $text2.Replace($old.Replace('\', '\\'), $dir.Replace('\', '\\'))
        }
        $stamp2 = Get-Date -Format 'yyyyMMdd-HHmmss'
        Copy-Item -LiteralPath $aup.FullName -Destination "$($aup.FullName).bak-$stamp2"
        [IO.File]::WriteAllText($aup.FullName, $text2, $utf8)
        foreach ($old in $targets2) {
            Write-Host "$($aup.Name): $old -> $dir"
        }
        continue
    }
    $bytes = [IO.File]::ReadAllBytes($aup.FullName)
    $text = $latin1.GetString($bytes)

    # 旧ルート候補を集める（\<トップフォルダ>\ の直前にあるドライブパス）
    $topFolders = @('ダウンロード', 'ピクチャ', 'デスクトップ', 'ドキュメント', 'ビデオ', 'ミュージック')
    $topLatin = @($topFolders | ForEach-Object {
        $latin1.GetString($sjis.GetBytes($_)) })
    $roots = @{}
    foreach ($top in $topLatin) {
        foreach ($escaped in @($false, $true)) {
            if ($escaped) {
                $marker = '\\' + $top + '\\'
                $drivePattern = '[A-Za-z]:\\\\'
            } else {
                $marker = '\' + $top + '\'
                $drivePattern = '[A-Za-z]:\\'
            }
            $idx = 0
            while (($idx = $text.IndexOf($marker, $idx,
                    [StringComparison]::OrdinalIgnoreCase)) -ge 0) {
                $headStart = [Math]::Max(0, $idx - 260)
                $head = $text.Substring($headStart, $idx - $headStart)
                $matches = [regex]::Matches($head, $drivePattern)
                if ($matches.Count -gt 0) {
                    $last = $matches[$matches.Count - 1]
                    $root = $head.Substring($last.Index)
                    if ($root -notmatch '[";=\x00]') {
                        $plain = $root.Replace('\\', '\')
                        $roots[$plain] = $true
                    }
                }
                $idx += $marker.Length
            }
        }
    }
    # 元のパス自体にトップフォルダ名が含まれていた場合の長い候補を除く
    $rootList = @($roots.Keys | Sort-Object Length)
    $kept = @()
    foreach ($r in $rootList) {
        $shadowed = $false
        foreach ($k in $kept) {
            foreach ($top in $topLatin) {
                if ($r.StartsWith($k + '\' + $top + '\',
                        [StringComparison]::OrdinalIgnoreCase)) {
                    $shadowed = $true
                }
            }
        }
        if (-not $shadowed) { $kept += $r }
    }
    $targets = @($kept | Where-Object {
        -not $_.Equals($newRoot, [StringComparison]::OrdinalIgnoreCase) })
    if ($targets.Count -eq 0) {
        Write-Host "$($aup.Name): 参照パスは現在の場所と一致している。書き換え不要。"
        continue
    }

    # 書き換えジョブを作る（通常形式と \\ 形式の両方）
    $jobs = @{}
    foreach ($old in $targets) {
        foreach ($escaped in @($false, $true)) {
            if ($escaped) {
                $oldForm = $old.Replace('\', '\\')
                $newForm = $newRoot.Replace('\', '\\')
            } else {
                $oldForm = $old
                $newForm = $newRoot
            }
            $idx = 0
            while (($idx = $text.IndexOf($oldForm, $idx,
                    [StringComparison]::OrdinalIgnoreCase)) -ge 0) {
                $enc = Get-Enclosing $text $idx ($idx + $oldForm.Length)
                $s = $enc[0]; $e = $enc[1]; $cap = $enc[2]
                if (-not $jobs.ContainsKey($s)) {
                    $oldStr = $text.Substring($s, $e - $s)
                    $newStr = $oldStr.Replace($oldForm, $newForm)
                    if ($newStr.Length -ge $cap) {
                        Write-Host "$($aup.Name): 新しいパスが長すぎて書き換えられない。"
                        Write-Host '専用フォルダを、もっと短いパスの場所へ移してほしい。'
                        exit 1
                    }
                    $jobs[$s] = @{ Cap = $cap; New = $newStr }
                }
                $idx += $oldForm.Length
            }
        }
    }
    if ($jobs.Count -eq 0) {
        Write-Host "$($aup.Name): 書き換え対象が見つからなかった。"
        continue
    }
    foreach ($s in @($jobs.Keys | Sort-Object -Descending)) {
        $job = $jobs[$s]
        $segment = $job.New + ("`0" * ($job.Cap - $job.New.Length))
        $text = $text.Substring(0, $s) + $segment +
                $text.Substring($s + $job.Cap)
    }
    $stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
    Copy-Item -LiteralPath $aup.FullName -Destination "$($aup.FullName).bak-$stamp"
    [IO.File]::WriteAllBytes($aup.FullName, $latin1.GetBytes($text))
    foreach ($old in $targets) {
        $oldDisp = $sjis.GetString($latin1.GetBytes($old))
        Write-Host "$($aup.Name): $oldDisp -> $dir"
    }
    Write-Host "$($jobs.Count) 箇所の参照パスを書き換えた。"
}
