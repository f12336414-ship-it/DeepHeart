# Only read the normal project cards and editor. Close each untouched form via Cancel.
function ProjectCardRows($doc) {
    $inside = $false
    foreach ($node in $doc.FindAll($descendants,[System.Windows.Automation.Condition]::TrueCondition)) {
        if ($node.Current.ControlType -eq [System.Windows.Automation.ControlType]::Text) {
            if ($node.Current.Name -eq '项目经历') { $inside=$true; continue }
            if ($inside -and $node.Current.Name -in @('工作经历','教育经历','资格证书','技能标签','语言能力','附件简历','附加信息')) { break }
        }
        if ($inside -and $node.Current.ClassName -like 'listItemViewInner*') { Write-Output $node }
    }
}
function ReadProjectCards($doc) {
    if (@(ElementsOfType $doc ([System.Windows.Automation.ControlType]::Edit)).Count) {
        throw '请先完成或关闭当前浏览器里的编辑。'
    }
    $cards = @(ProjectCardRows $doc)
    $summaries = @()
    foreach ($card in $cards) {
        $labels = @(ElementsOfType $card ([System.Windows.Automation.ControlType]::Text) | ForEach-Object { $_.Current.Name.Trim() })
        if ($labels.Count -lt 2) { throw '项目卡片内容不完整。' }
        $summaries += @{ name=$labels[0]; card=($labels -join "`n") }
    }
    foreach ($item in $summaries) {
        $target = @(ProjectCardRows $doc | Where-Object {
            $labels=@(ElementsOfType $_ ([System.Windows.Automation.ControlType]::Text)); $labels.Count -and $labels[0].Current.Name -eq $item.name })
        if ($target.Count -ne 1) { throw '项目名称在浏览器中不唯一。' }
        InvokeExact $target[0]
        $byId = { param($id) $doc.FindFirst($descendants,[System.Windows.Automation.PropertyCondition]::new(
            [System.Windows.Automation.AutomationElement]::AutomationIdProperty,$id)) }
        $until=[DateTime]::UtcNow.AddSeconds(4)
        do { $inputName=& $byId 'name'; if ($inputName) { break }; Start-Sleep -Milliseconds 80 } while ([DateTime]::UtcNow -lt $until)
        if (-not $inputName -or $inputName.GetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern).Current.Value -ne $item.name) {
            throw '打开的表单与选中的项目不一致。'
        }
        try {
            $fields=@{}
            foreach ($key in @('name','startDate','endDate','title','compName','desc','duty','achievement')) {
                $element=& $byId $key
                if (-not $element) { throw '项目表单缺少预期字段。' }
                $value=$null
                if (-not $element.TryGetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern,[ref]$value)) {
                    throw '无法读取项目字段。'
                }
                $fields[$key]=$value.Current.Value
                if ($key -eq 'compName' -and -not $fields[$key]) {
                    $shell=$walker.GetParent($walker.GetParent($element))
                    $selected=@($shell.FindAll($descendants,[System.Windows.Automation.Condition]::TrueCondition) |
                        Where-Object { $_.Current.ClassName -match 'select-selection-item' })
                    if ($selected.Count -eq 1) {
                        $texts=@(ElementsOfType $selected[0] ([System.Windows.Automation.ControlType]::Text) | ForEach-Object {$_.Current.Name})
                        $fields[$key]=($texts -join '').Trim()
                        if (-not $fields[$key]) { $fields[$key]=$selected[0].Current.Name.Trim() }
                    }
                }
            }
            $item.fields=$fields
        } finally {
            $cancel=@(ElementsOfType $doc ([System.Windows.Automation.ControlType]::Button) | Where-Object {
                $_.Current.Name.Trim() -eq '取消' -and $_.Current.ClassName -match 'btnCancel' })
            if ($cancel.Count -ne 1) { throw '未能关闭未修改的项目表单。' }
            InvokeExact $cancel[0]
            Start-Sleep -Milliseconds 100
        }
        Write-Output $item
    }
}
function RefreshProjectView($window,$doc) {
    if (@(ElementsOfType $doc ([System.Windows.Automation.ControlType]::Edit)).Count) { throw '当前有打开的编辑表单。' }
    $buttons=@(ElementsOfType $window ([System.Windows.Automation.ControlType]::Button) | Where-Object {
        $_.Current.ClassName -eq 'ReloadButton' -and $_.Current.Name -match '^(Reload|重新加载|刷新)$' })
    if ($buttons.Count -ne 1) { throw '未找到浏览器重新载入按钮。' }
    InvokeExact $buttons[0]
    Start-Sleep -Milliseconds 900
}
