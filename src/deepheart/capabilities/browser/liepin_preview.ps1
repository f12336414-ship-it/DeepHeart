# Read a PDF through the file card and the official preview's accessible text layer.
function ReadAttachmentPages($window, $card, [string]$filename) {
    if ([IO.Path]::GetExtension($filename) -ne '.pdf') { throw '当前附件预览只支持 PDF。' }
    $selector = [System.Windows.Automation.SelectionItemPattern]::Pattern
    $resumeTabs = @(ElementsOfType $window ([System.Windows.Automation.ControlType]::TabItem) | Where-Object {
        $_.Current.Name -match '^我的简历.*猎聘' -and $_.GetCurrentPattern($selector).Current.IsSelected })
    if ($resumeTabs.Count -ne 1) { throw '未能核对来源简历页。' }
    $stem = [IO.Path]::GetFileNameWithoutExtension($filename)
    InvokeExact $card
    $until = [DateTime]::UtcNow.AddSeconds(14)
    $preview = $null
    do {
        Start-Sleep -Milliseconds 220
        $selected = @(ElementsOfType $window ([System.Windows.Automation.ControlType]::TabItem) | Where-Object {
            $_.GetCurrentPattern($selector).Current.IsSelected })
        if ($selected.Count -ne 1 -or $selected[0].Current.Name -notmatch ('^' + [regex]::Escape($stem) + '(?:\.pdf)?(?: - .*使用.*| - Memory usage.*)?$')) { continue }
        $boxes = @(ElementsOfType $window ([System.Windows.Automation.ControlType]::Edit) |
            Where-Object { $_.Current.Name -match '地址|Address and search' })
        if ($boxes.Count -ne 1) { continue }
        $address = $boxes[0].GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern).Current.Value
        if ($address -notmatch '^(?:https://)?wow\.liepin\.com/[^?# ]+/index\.html(?:[?#]|$)') { continue }
        $documents = @(ElementsOfType $window ([System.Windows.Automation.ControlType]::Document))
        if ($documents.Count -eq 1) { $preview = $documents[0] }
    } while (-not $preview -and [DateTime]::UtcNow -lt $until)
    if (-not $preview) { throw '未能核对猎聘附件预览的文件名和来源。' }
    try {
        $prop = [System.Windows.Automation.AutomationElement]::ClassNameProperty
        $pageCondition = [System.Windows.Automation.PropertyCondition]::new($prop,'page')
        $layerCondition = [System.Windows.Automation.PropertyCondition]::new($prop,'textLayer')
        $until = [DateTime]::UtcNow.AddSeconds(10)
        do {
            $pages = @($preview.FindAll($descendants,$pageCondition))
            if ($pages.Count) { break }
            Start-Sleep -Milliseconds 150
        } while ([DateTime]::UtcNow -lt $until)
        if ($pages.Count -lt 1 -or $pages.Count -gt 40) { throw '附件页数无法完整核对。' }
        $totalLabel = @(ElementsOfType $preview ([System.Windows.Automation.ControlType]::Text) | Where-Object {
            $_.Current.Name.Trim() -eq ('/ ' + $pages.Count) })
        if ($totalLabel.Count -ne 1) { throw '附件预览页数与页码不一致。' }
        foreach ($page in $pages) {
            $scroll = $null
            if ($page.TryGetCurrentPattern([System.Windows.Automation.ScrollItemPattern]::Pattern,[ref]$scroll)) { $scroll.ScrollIntoView() }
            $until = [DateTime]::UtcNow.AddSeconds(6)
            $printed = $false
            do {
                Start-Sleep -Milliseconds 160
                $layer = $page.FindFirst($descendants,$layerCondition)
                if (-not $layer) { continue }
                $texts = @(ElementsOfType $layer ([System.Windows.Automation.ControlType]::Text))
                if (-not $texts.Count) { continue }
                $lines = [Collections.Generic.List[string]]::new()
                $line = [Text.StringBuilder]::new()
                $lastTop = $null
                foreach ($text in $texts) {
                    $word = $text.Current.Name
                    if (-not $word) { continue }
                    $top = $text.Current.BoundingRectangle.Top
                    if ($null -ne $lastTop -and [Math]::Abs($top - $lastTop) -gt 4 -and $line.Length) {
                        $lines.Add($line.ToString().Trim())
                        $line.Clear() | Out-Null
                    }
                    [void]$line.Append($word)
                    $lastTop = $top
                }
                if ($line.Length) { $lines.Add($line.ToString().Trim()) }
                $pageText = ($lines -join "`n").Trim()
                if ($pageText) { Write-Output $pageText; $printed = $true; break }
            } while ([DateTime]::UtcNow -lt $until)
            if (-not $printed) { throw '附件存在未读出的页面，无法核对项目完整性。' }
        }
    } finally {
        $resumeTabs[0].GetCurrentPattern($selector).Select()
    }
}
