# Use only the verified resume tab. The user's browser owns its login session.
param([ValidateSet('attachment-controls','attachment-menu','attachment-source','project-audit','project-refresh','sync','confirm','result')][string]$Action='attachment-controls',
      [string]$Expected='', [string]$Dialog='', [string]$Baseline='')
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
$descendants = [System.Windows.Automation.TreeScope]::Descendants
function ElementsOfType($element, $type) {
    $condition = [System.Windows.Automation.PropertyCondition]::new(
        [System.Windows.Automation.AutomationElement]::ControlTypeProperty, $type)
    return $element.FindAll($descendants, $condition)
}
$matchesPage = @()
$windows = [System.Windows.Automation.AutomationElement]::RootElement.FindAll(
    [System.Windows.Automation.TreeScope]::Children, [System.Windows.Automation.Condition]::TrueCondition)
$browsers = @(Get-Process chrome,msedge -ErrorAction SilentlyContinue | ForEach-Object Id)
foreach ($window in $windows) {
    if ($window.Current.ProcessId -notin $browsers -or $window.Current.ClassName -ne 'Chrome_WidgetWin_1') { continue }
    if ($window.Current.Name -notmatch '我的简历.*猎聘') {
        $tabs = @(ElementsOfType $window ([System.Windows.Automation.ControlType]::TabItem) |
            Where-Object { $_.Current.Name -match '^我的简历.*猎聘' })
        if ($tabs.Count -ne 1) { continue }
        $selection = $null
        if (-not $tabs[0].TryGetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern,[ref]$selection)) { continue }
        $selection.Select()
    }
    foreach ($box in @(ElementsOfType $window ([System.Windows.Automation.ControlType]::Edit))) {
        if ($box.Current.Name -notmatch '地址|Address and search') { continue }
        $value = $null
        if ($box.TryGetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern, [ref]$value) -and
            $value.Current.Value -match '^(https://)?c\.liepin\.com/resume/edit/?([?#].*)?$') {
            $matchesPage += $window
            break
        }
    }
}
if ($matchesPage.Count -ne 1) { throw '需要打开唯一的猎聘「我的简历」页并完成登录。' }
$docs = @(ElementsOfType $matchesPage[0] ([System.Windows.Automation.ControlType]::Document))
if ($docs.Count -lt 1) { throw '简历页尚未显示。' }
$items = @()
$cards = @()
$walker = [System.Windows.Automation.TreeWalker]::ControlViewWalker
function HashText([string]$text) {
    $sha = [Security.Cryptography.SHA256]::Create()
    try { return ([BitConverter]::ToString($sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($text)))).Replace('-','').ToLowerInvariant() }
    finally { $sha.Dispose() }
}
function ProfessionalRecord($doc) {
    $rows = @()
    $current = ''
    foreach ($node in (ElementsOfType $doc ([System.Windows.Automation.ControlType]::Text))) {
        $s = $node.Current.Name.Trim()
        if ($s -in @('求职期望','求职意向','工作经历','教育经历','项目经历','自我评价','个人优势','专业技能','资格证书','语言能力','技能标签','附加信息')) {
            $current = $s; $rows += "【$s】"; continue
        }
        if ($s -in @('附件简历','个人作品','隐私设置','基本信息','个人信息')) { $current = ''; continue }
        if ($current -and $s -and $s -notin @('添加','编辑','删除','更多','展开','收起','保存','取消') -and $s -notmatch '^(?:\d{1,2}:\d{2}|[+-]?\d+%|上传)$') {
            $rows += $s
        }
    }
    return ($rows -join "`n").Trim()
}
function CurrentDialog($doc) {
    $all = $doc.FindAll($descendants,[System.Windows.Automation.Condition]::TrueCondition)
    $modals = @($all | Where-Object { -not $_.Current.IsOffscreen -and $_.Current.ClassName -match '(?:^|\s)(?:ant-modal-content|ant-modal-confirm-body-wrapper)(?:$|\s)' })
    foreach ($modal in $modals) {
        $labels = @($modal.FindAll($descendants,[System.Windows.Automation.Condition]::TrueCondition) |
            ForEach-Object { $_.Current.Name.Trim() } | Where-Object { $_ -and $_.Length -le 350 } | Select-Object -Unique)
        $body = $labels -join "`n"
        if ($body -notmatch '附件|同步|解析' -or $body -notmatch '简历') { continue }
        $buttons = @(ElementsOfType $modal ([System.Windows.Automation.ControlType]::Button) | Where-Object {
            -not $_.Current.IsOffscreen -and ($_.Current.Name -replace '\s','') -in @('同步','开始同步','确认同步','确定同步','确定','确认','继续','覆盖并同步') })
        if ($buttons.Count -eq 1) { return @{ text=$body; fingerprint=(HashText $body); button=$buttons[0] } }
    }
}
foreach ($element in $docs[0].FindAll($descendants, [System.Windows.Automation.Condition]::TrueCondition)) {
    $label = $element.Current.Name
    if ($label.Length -lt 1 -or $label.Length -gt 120) { continue }
    if ($label -notmatch '附件|导入|解析|同步|在线简历|上传简历|下载|预览|\.pdf\b|\.docx?\b') { continue }
    $items += [pscustomobject]@{ label = $label; type = $element.Current.ControlType.ProgrammaticName }
    if ($label -match '\.(pdf|docx?)$') {
        $parent = $walker.GetParent($element)
        if ($parent -and $parent.Current.ClassName -like 'attachmentCard*') { $cards += $parent }
    }
}
function InvokeExact($element) {
    $invoke = $null
    if (-not $element.TryGetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern, [ref]$invoke)) {
        throw '这个控件未开放可调用的操作。'
    }
    $invoke.Invoke()
}
if ($cards.Count -ne 1) { throw '需要在猎聘简历页明确选定唯一附件。' }
$labels = @(ElementsOfType $cards[0] ([System.Windows.Automation.ControlType]::Text) | ForEach-Object { $_.Current.Name.Trim() })
$files = @($labels | Where-Object { $_ -match '\.(pdf|docx?)$' })
if ($files.Count -ne 1) { throw '无法核对附件名称。' }
$fingerprint = HashText ((@('https://c.liepin.com/resume/edit',$matchesPage[0].Current.NativeWindowHandle) + $labels) -join '|')
if ($Expected -and $fingerprint -ne $Expected) { throw '浏览器窗口、账号页面或附件信息已变化，请重新选择。' }
$result = @{ site='c.liepin.com'; source=$files[0]; details=$labels; fingerprint=$fingerprint; operation=$Action }
if ($Action -in @('project-audit','project-refresh')) {
    if (-not $Expected) { throw '请先把这个简历窗口配对到原任务。' }
    . (Join-Path $PSScriptRoot 'liepin_project_view.ps1')
    if ($Action -eq 'project-audit') { $result.projects = @(ReadProjectCards $docs[0]) }
    else {
        RefreshProjectView $matchesPage[0] $docs[0]
        $result | ConvertTo-Json -Depth 3 -Compress
        return
    }
}
if ($Action -eq 'attachment-source') {
    . (Join-Path $PSScriptRoot 'liepin_preview.ps1')
    $result.pages = @(ReadAttachmentPages $matchesPage[0] $cards[0] $files[0])
    $result.page_count = $result.pages.Count
    $result.source_digest = HashText ($result.pages -join "`f")
}
if ($Action -in @('sync','confirm') -and -not $Expected) { throw '需要此次附件操作的确认指纹。' }
if ($Action -eq 'sync' -and (-not $Baseline -or (HashText (ProfessionalRecord $docs[0])) -ne $Baseline)) {
    throw '线上资料已变化，请重新核对本次同步。'
}
if ($Action -in @('attachment-menu','sync')) {
        $condition = [System.Windows.Automation.PropertyCondition]::new(
            [System.Windows.Automation.AutomationElement]::NameProperty, 'ellipsis')
        $menu = $cards[0].FindFirst($descendants, $condition)
        if (-not $menu) { throw '附件没有更多操作菜单。' }
        $scroll = $null
        if ($menu.TryGetCurrentPattern([System.Windows.Automation.ScrollItemPattern]::Pattern,[ref]$scroll)) { $scroll.ScrollIntoView() }
        Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
public static class ResumeWindow {
    [StructLayout(LayoutKind.Sequential)] public struct Point { public int X, Y; }
    [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr w);
    [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")] public static extern IntPtr WindowFromPoint(Point p);
    [DllImport("user32.dll")] public static extern IntPtr GetAncestor(IntPtr w, uint flag);
    [DllImport("user32.dll")] public static extern bool SetCursorPos(int x, int y);
    [DllImport("user32.dll")] public static extern IntPtr SetThreadDpiAwarenessContext(IntPtr value);
}
'@
        $handle = [IntPtr]$matchesPage[0].Current.NativeWindowHandle
        [void][ResumeWindow]::SetThreadDpiAwarenessContext([IntPtr](-4))
        [void][ResumeWindow]::SetForegroundWindow($handle)
        Start-Sleep -Milliseconds 180
        $rect = $menu.Current.BoundingRectangle
        $point = New-Object ResumeWindow+Point
        $point.X = [int]($rect.X+$rect.Width/2); $point.Y = [int]($rect.Y+$rect.Height/2)
        if ([ResumeWindow]::GetForegroundWindow() -ne $handle -or [ResumeWindow]::GetAncestor([ResumeWindow]::WindowFromPoint($point),2) -ne $handle) {
            throw '请将猎聘简历窗口置于前台，以打开附件操作菜单。'
        }
        [void][ResumeWindow]::SetCursorPos($point.X,$point.Y)
        Start-Sleep -Milliseconds 650
        $opened = @($docs[0].FindAll($descendants,[System.Windows.Automation.Condition]::TrueCondition) |
            Where-Object { -not $_.Current.IsOffscreen -and $_.Current.Name -in @('下载','下载附件','下载简历','下载附件简历','预览','同步至在线简历','解析','重命名','替换','删除') } |
            ForEach-Object { [pscustomobject]@{label=$_.Current.Name;type=$_.Current.ControlType.ProgrammaticName} })
        $items += $opened
        $syncs = @(ElementsOfType $docs[0] ([System.Windows.Automation.ControlType]::MenuItem) |
            Where-Object { -not $_.Current.IsOffscreen -and $_.Current.Name -eq '同步至在线简历' })
        $result.available = $syncs.Count -eq 1
        if ($Action -eq 'sync') {
            if (-not $result.available) { throw '未找到这份附件对应的同步操作。' }
            InvokeExact $syncs[0]
        }
}
if ($Action -eq 'confirm') {
    $modal = CurrentDialog $docs[0]
    if (-not $modal -or -not $Dialog -or $modal.fingerprint -ne $Dialog) { throw '平台确认内容已变化。' }
    InvokeExact $modal.button
}
if ($Action -in @('sync','confirm','result')) {
    $result.status = 'readback'
    $end = [DateTime]::UtcNow.AddSeconds($(if ($Action -eq 'result') { 0 } else { 6 }))
    do {
        $modal = CurrentDialog $docs[0]
        if ($modal) {
            $result.status='dialog'; $result.dialog=$modal.text; $result.dialog_digest=$modal.fingerprint; break
        }
        $signals = @($docs[0].FindAll($descendants,[System.Windows.Automation.Condition]::TrueCondition) |
            Where-Object { -not $_.Current.IsOffscreen -and $_.Current.Name.Length -lt 90 -and $_.Current.Name -match '(?:同步|解析|导入)(?:简历)?成功|简历已同步' } |
            ForEach-Object { $_.Current.Name } | Select-Object -First 1)
        if ($signals.Count) { $result.status='acknowledged'; $result.receipt=$signals[0]; break }
        if ([DateTime]::UtcNow -lt $end) { Start-Sleep -Milliseconds 250 }
    } while ([DateTime]::UtcNow -lt $end)
}
$record = ProfessionalRecord $docs[0]
$result.record_digest = HashText $record
if ($Action -eq 'result') { $result.record = $record }
$result.controls = @($items | Where-Object { $_.label -match '附件|^同步|^解析|^预览/下载简历' } | Sort-Object label,type -Unique)
$result | ConvertTo-Json -Depth 5 -Compress
