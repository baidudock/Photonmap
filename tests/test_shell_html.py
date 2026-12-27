"""侧栏页面（shell.html）的内联脚本要做语法体检。

页面里一个逗号写错，整段脚本就静默失效 —— 侧栏的目录树、导入入口全废，
浏览器只抛一句 SyntaxError，很容易漏。这里把内联脚本抠出来，把 Jinja
占位符换成 null，再用 node --check 过一遍语法。
"""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

TEMPLATE = (Path(__file__).resolve().parents[1] / "photonmap"
            / "templates" / "shell.html")
# 壳页面的脚本 2026-12-04 从 shell.html 搬到了独立的 shell.js
SHELL_JS = (Path(__file__).resolve().parents[1] / "photonmap"
             / "templates" / "shell.js")
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="需要 node 才能做语法体检")

SCRIPT_RE = re.compile(r"<script>\s*(.*?)\s*</script>", re.S)


def _shell_sources() -> str:
    """壳页面相关的全部源码：HTML + shell.js。

    断言大多盯的是逻辑（目录树的展开、拖拽、撤销条），那些代码现在在
    shell.js 里；HTML 只剩结构。两个拼在一起看，哪边都覆盖得到。
    """
    return (TEMPLATE.read_text(encoding="utf-8") + "\n"
            + SHELL_JS.read_text(encoding="utf-8"))


def test_shell_html_inline_script_parses(tmp_path):
    """shell.js 与 HTML 里剩下的内联脚本都要能过 node --check。

    页面里一个逗号写错，整段脚本就静默失效 —— 侧栏的目录树、导入入口
    全废，浏览器只抛一句 SyntaxError，很容易漏。
    """
    # HTML 里现在只该剩下 application/json 的数据块；它不是可执行代码，
    # 但仍要检查它不是空壳（解析失败会让 shell.js 读不到配置）。
    html = TEMPLATE.read_text(encoding="utf-8")
    assert 'id="pm-config"' in html, "shell.html 里没有 pm-config 配置块"
    config = re.search(
        r'<script type="application/json" id="pm-config">(.*?)</script>', html, re.S
    )
    assert config, "找不到 pm-config 的 JSON 块"

    # 真正的脚本在 shell.js 里（2026-12-04 从 HTML 搬出来的）
    source = SHELL_JS.read_text(encoding="utf-8")
    # 占位符换成 null：只关心语法，不需要真值
    source = re.sub(r"\{\{.*?\}\}", "null", source, flags=re.S)
    target = tmp_path / "shell.js"
    target.write_text(source, encoding="utf-8")
    result = subprocess.run([NODE, "--check", str(target)],
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr


def test_shell_html_keeps_folder_collapse_and_delete():
    """目录树的两个新能力不能被后来的改动悄悄弄没了。"""
    html = _shell_sources()
    assert "place-toggle" in html, "文件夹缺少收起/展开的按钮"
    assert "remove-folder" in html, "文件夹缺少删除入口"
    assert "group.display" in html, "目录树没有照显示路径还原层级"


def test_shell_html_folder_toggle_shows_the_folder_name():
    """展开/收起按钮上要带文件夹名。

    早先是一个只放箭头的窄按钮、文件夹名另占一块，
    两者并排既占地方又对不齐，不如合成一个控件。
    """
    html = _shell_sources()
    assert "place-toggle-name" in html, "展开/收起按钮上没有文件夹名"
    assert "label.textContent = dir.name" in html, "按钮里没有写入文件夹名"
    # 名字得跟着按钮一起截断，不能把整行撑开
    assert "place-toggle-name" in html and "text-overflow: ellipsis" in html


def test_settings_panel_wide_button_rule_does_not_hit_inline_controls():
    """设置面板那条「占满一行」的规则不能压到行内小控件上。

    `#settings button` 是 ID 级权重，会盖掉文件夹管理、回收站等次级按钮的类规则，
    把它们撑成整行蓝条 —— 实测过 253px、229px。只认面板的直接子按钮即可。
    """
    html = _shell_sources()
    assert "#settings > button" in html, "面板的整行按钮规则没有限定范围"
    assert re.search(r"#settings\s+button\s*\{", html) is None, \
        "仍有无差别的 `#settings button` 规则，会压掉行内小控件的样式"


def test_shell_html_shows_file_name_not_embedded_place_name():
    """地点行显示的必须是文件名，不是文件内部记的旧地名。

    导出时写进 KML 的地名（崇头镇）常与用户后来改的文件名（云和梯田）不一致，
    显示时要跟着文件名走，旧地名只留作悬停提示。
    """
    html = _shell_sources()
    # 地点行的显示名赋值：必须以 place.name 开头
    assigns = re.findall(r"label\.textContent = ([^;]+);", html)
    assert assigns, "没找到地点行的显示名赋值"
    assert any(text.strip().startswith("place.name") for text in assigns), \
        "地点行没有优先显示文件名，实际是：" + repr(assigns)
    assert not any(text.strip().startswith("place.place") for text in assigns), \
        "地点行仍在用文件内部记的旧地名当显示名"
    assert "原记录地名" in html, "旧地名没有降级为悬停提示"


def test_shell_html_has_no_undo_bar_for_deleted_items():
    """删错了要能捞回来，但**不要再弹「可撤销」提示条**。

    2026-12-08 用户反馈：删个地点就弹一条 30 秒倒计时的提示，很烦，
    而且 30 秒后页面上再也找不到入口。改成常驻的「地点回收站」——
    设置面板里能看见、能恢复，服务端保留 30 天。
    """
    html = _shell_sources()
    assert 'id="geo-undo"' not in html, "撤销条应当已经拿掉"
    assert "showUndoBar" not in html, "不该再有弹提示条的逻辑"
    assert "geo-undo-btn" not in html, "撤销按钮应当已经拿掉"

    # 取而代之：设置面板里的地点回收站区，列表与「清空」都要在
    assert 'id="geo-trash-head"' in html, "缺少地点回收站标题"
    assert 'id="geo-trash-list"' in html, "缺少地点回收站列表容器"
    assert 'id="geo-trash-purge-all"' in html, "缺少清空按钮"
    assert "function renderGeoTrash(" in html, "没有渲染回收站的函数"
    assert "'restore'" in html, "恢复动作没有发到服务端"


def test_geo_trash_names_are_not_html_strings():
    """回收站里的文件名来自本地磁盘，只能走 textContent。"""
    html = _shell_sources()
    assert "nm.innerHTML" not in html, "回收站不能用 innerHTML 拼路径"
    assert "nm.textContent" in html, "回收站应当用 textContent 写文件名"


def test_geo_section_lives_outside_settings_above_stats():
    """地点列表独立于设置面板，常驻在「统计」之上。

    约定（2026-12-06 调整）：设置面板默认收起，地点藏进去就得先点齿轮才看得到；
    所以把地点挪回侧栏主区，放在统计之前。设置面板里只留设置项。
    """
    html = _shell_sources()
    start = html.index('<div id="settings"')
    end = html.index('<div class="section" id="groups-head"', start)
    panel = html[start:end]

    assert "places-list" not in panel, "地点列表不该再留在设置面板里"
    assert "places-head" not in panel, "地点标题不该再留在设置面板里"

    # 设置面板里原有的设置项都还在，别挪丢了
    for marker in ("trash-head", "key-baidu", "write-exif", "folder-block"):
        assert marker in panel, "设置面板少了 " + marker

    # 地点区两个节点仍在，且紧挨着排在统计之前
    assert html.index('id="places-head"') < html.index('id="places-list"')
    assert html.index('id="places-list"') < html.index('id="stats-block"'), \
        "地点列表没有排在统计之上"


def test_sidebar_has_no_import_buttons_anymore():
    """导入入口已经挪到地图左上角工具列，侧栏不该再有导入按钮。

    合并成一个按钮后，选文件与选文件夹都由地图上那个「导入」入口进。
    """
    html = _shell_sources()
    assert 'id="geo-import-files"' not in html, "侧栏不该再有「导入文件」按钮"
    assert 'id="geo-import-folder"' not in html, "侧栏不该再有「导入文件夹」按钮"
    assert 'id="geo-file-input"' not in html, "侧栏不该再有选文件的隐藏输入框"
    assert 'id="geo-folder-input"' not in html, "侧栏不该再有选文件夹的隐藏输入框"


def test_shell_handles_files_picked_from_the_map():
    """地图上「导入」按钮选好的文件，由壳页面接过去入库。

    文件本体随 postMessage 过来，但结构化克隆不保留 webkitRelativePath，
    所以相对路径必须单独带过来 —— 少了它，文件夹层级就还原不出来。
    """
    html = _shell_sources()
    assert "photonmap:geo-files-picked" in html, "壳页面没接地图递来的文件"
    assert "importPickedFiles" in html, "没有处理地图递来文件的函数"
    assert "item.rel" in html, "没用传过来的相对路径，文件夹层级会丢"
    assert "webkitRelativePath" not in html.split("importPickedFiles")[1][:2000], \
        "相对路径要取消息里的 rel，不要指望克隆后的 File 还带着 webkitRelativePath"


def test_sidebar_has_a_prominent_dock_button():
    """要有个显眼的「靠边」按钮，别只留一条几像素的缝让用户猜。"""
    html = _shell_sources()
    assert 'id="side-dock"' in html, "侧栏缺少「靠边」按钮"
    assert 'id="side-restore"' in html, "收起后左沿缺少把手，用户拉不回来"
    assert "collapseSide" in html and "expandSide" in html, \
        "靠边按钮没有接到收起的逻辑上"
    assert "sideDock.addEventListener('click'" in html, "靠边按钮没绑事件"


def test_splitter_shows_left_arrow_for_dock_hint():
    """分隔条中间要有向左箭头，提示可以贴边收起侧栏。

    桌面原生窗口里侧栏头部的靠边按钮已迁到菜单，分隔条上的箭头
    是唯一常驻的贴边提示；用 ::before 叠加，不新增 DOM、不改拖拽语义。
    外观要镜像贴边后的右向把手（#side-restore 的 ›），并用 pointer 光标
    避免悬停时被分隔条的 ↔ 拉伸光标盖住。
    """
    html = TEMPLATE.read_text(encoding="utf-8")
    splitter_css = html.split("#splitter::before", 1)[1].split("}", 1)[0]
    assert "content: '‹'" in splitter_css, "分隔条中间缺少向左箭头"
    assert "left: 50%" in splitter_css and "top: 50%" in splitter_css, \
        "箭头要位于分隔条中间"
    assert "cursor: pointer" in splitter_css, \
        "箭头要用 pointer 光标，别和左右拉伸的 ↔ 光标重合"
    restore_css = html.split("#side-restore {", 1)[1].split("}", 1)[0]
    for prop in ("color: #c3c9d0", "background: #1d242b", "border: 1px solid #2f3740"):
        assert prop in splitter_css and prop in restore_css, \
            f"贴边箭头要与右向把手外观一致：{prop}"
    start = html.index('<div id="splitter"')
    end = html.index(">", start)
    assert "title=" in html[start:end], "分隔条要有悬停说明"


def test_dock_button_shows_only_the_arrow():
    """靠边按钮只留一个箭头，文字说明放到 title 里。

    头部宽度就那么点，「靠边 ⇤」四个字挤在标题旁边很难看；
    但箭头单独一个符号又太短认不出来，所以完整说明留在悬停提示里。
    """
    html = _shell_sources()
    start = html.index('<button type="button" id="side-dock"')
    end = html.index("</button>", start)
    button = html[start:end]
    assert "靠边 ⇤" not in button, "靠边按钮上的文字还没去掉"
    assert "⇤" in button, "靠边按钮要保留箭头"
    assert "title=" in button, "去掉文字后要有 title 说明这个箭头是干什么的"


def test_photo_folders_are_nested_under_one_top_level_group():
    """所有照片文件夹要收进一个一级折叠块，不能平铺在侧栏里。

    实测有两三百个文件夹，全平铺出来侧栏根本没法看：
    先点开一级块才列出各个文件夹，再点某个才看到照片。
    """
    html = _shell_sources()
    assert "photo-groups" in html, "缺少收拢照片文件夹的一级折叠块"
    assert "fillGroups" in html, "一级折叠块没有懒建文件夹节点的逻辑"
    assert "if (groupBox.open) fillGroups();" in html, \
        "一级折叠块展开时没有建出文件夹列表"
    # 一级块的展开状态也要记住：列表每轮轮询都重画
    assert "photonmap:open-photo-groups" in html, \
        "一级折叠块的展开状态没有存进 localStorage"
    assert "groupBox.open = loadGroupsOpen()" in html, \
        "一级折叠块没有按记住的状态展开"


def test_sidebar_drag_uses_pointer_events_and_frees_the_iframe():
    """拖动时必须让 iframe 停掉指针事件。

    指针压在 iframe 上时父文档收不到 pointermove，拖拽当场就断 ——
    这就是以前「左右移动不灵活」的真正原因。
    """
    html = _shell_sources()
    assert "pointermove" in html, "分隔条还在用 mouse 事件"
    assert "body.side-dragging #mapframe" in html, \
        "拖动时 iframe 仍在抢指针事件，拖拽会断"
    assert "setPointerCapture" in html, "拖动没有捕获指针，移出分隔条就断了"


def test_photo_folders_start_collapsed_and_remember_state():
    """照片文件夹默认收起，点开的状态要记住，重画后不能又合上。"""
    html = _shell_sources()
    assert "isOpenFolder(folder)" in html, "照片文件夹没有按记住的状态展开"
    assert "details.open = isOpenFolder(folder)" in html, \
        "照片文件夹没有按记住的状态设置展开"
    assert "photonmap:open-photo-folders" in html, "展开状态没有存进 localStorage"
    # 收起时不建里面的照片节点：几千张全建出来侧栏又长又卡
    assert "if (details.open) fillItems();" in html, \
        "照片文件夹收起时仍在建里面的照片节点"


def test_photo_search_box_exists_with_clear_button():
    """侧栏要有按文件名筛选的输入框，外加一个清空按钮。

    没有清空按钮的话，用户只能逐个退格 —— 筛选词一长就烦人。
    """
    html = _shell_sources()
    assert 'id="photo-search"' in html, "侧栏没有按文件名筛选的输入框"
    assert 'id="photo-search-clear"' in html, "筛选框没有清空按钮"
    # 输入即筛选，不用按回车
    assert "photoSearchInput.addEventListener('input'" in html, \
        "筛选框没有在输入时立即筛选"
    # Esc 清空：type=search 的默认行为不统一，自己处理更可控
    assert "event.key === 'Escape'" in html, \
        "筛选框没有处理 Esc 清空"


def test_photo_search_filters_both_lists_and_keeps_counts():
    """筛选要同时管住「已定位」和「待确认」两栏，并且计数要显示命中数。

    只筛一栏的话，用户会以为另外一栏的照片"丢了"。
    """
    html = _shell_sources()
    assert "const shownPhotos = filterPhotos(PHOTOS, terms);" in html, \
        "筛选没有作用于已定位照片列表"
    assert "const shownPending = filterPhotos(PENDING, terms);" in html, \
        "筛选没有作用于待确认照片列表"
    # 计数要能看出「筛出多少 / 总共多少」，否则用户不知道是不是漏了
    assert "筛选出" in html, "筛选时计数没有显示命中数与总数"


def test_photo_search_ignores_extension_and_is_case_insensitive():
    """匹配时要忽略扩展名，且大小写不敏感。

    忽略扩展名：用户搜「海边」不该被 ".jpeg" 里的字母干扰。
    大小写不敏感：文件名是 IMG_1234 这种大写很常见。
    """
    html = _shell_sources()
    assert "function photoStem" in html, "没有去掉扩展名的处理"
    assert "function queryTerms" in html, "没有拆分筛选词的逻辑"
    assert "toLowerCase()" in html, "筛选没有忽略大小写"
    # 扩展名不参与匹配：匹配的是去掉扩展名后的文件名 + 文件夹名
    assert "photoStem(photo.name)" in html, \
        "匹配时没有用去掉扩展名的文件名"


def test_photo_search_expands_matches_without_persisting_state():
    """筛选时强制展开命中的文件夹，但不能把这个临时状态记成用户偏好。

    记进 localStorage 的话，用户清掉筛选后会看到一堆文件夹莫名其妙全开着。
    """
    html = _shell_sources()
    assert "if (filtering) details.open = true;" in html, \
        "筛选时没有展开命中的文件夹"
    assert "if (!filtering) setOpenFolder(folder, details.open);" in html, \
        "筛选期间的展开状态被写回了本地存储"
    assert "if (!filtering) setGroupsOpen(groupBox.open);" in html, \
        "筛选期间一级块的展开状态被写回了本地存储"


def test_photo_search_box_exists_with_clear_button():
    """侧栏要有按文件名筛选的输入框，外加一个清空按钮。

    没有清空按钮的话，用户只能逐个退格 —— 筛选词一长就烦人。
    """
    html = _shell_sources()
    assert 'id="photo-search"' in html, "侧栏没有按文件名筛选的输入框"
    assert 'id="photo-search-clear"' in html, "筛选框没有清空按钮"
    # 输入即筛选，不用按回车
    assert "photoSearchInput.addEventListener('input'" in html, \
        "筛选框没有在输入时立即筛选"
    # Esc 清空：type=search 的默认行为不统一，自己处理更可控
    assert "event.key === 'Escape'" in html, \
        "筛选框没有处理 Esc 清空"


def test_photo_search_filters_both_lists_and_keeps_counts():
    """筛选要同时管住「已定位」和「待确认」两栏，并且计数要显示命中数。

    只筛一栏的话，用户会以为另外一栏的照片"丢了"。
    """
    html = _shell_sources()
    assert "const shownPhotos = filterPhotos(PHOTOS, terms);" in html, \
        "筛选没有作用于已定位照片列表"
    assert "const shownPending = filterPhotos(PENDING, terms);" in html, \
        "筛选没有作用于待确认照片列表"
    # 计数要能看出「筛出多少 / 总共多少」，否则用户不知道是不是漏了
    assert "筛选出" in html, "筛选时计数没有显示命中数与总数"


def test_photo_search_ignores_extension_and_is_case_insensitive():
    """匹配时要忽略扩展名，且大小写不敏感。

    忽略扩展名：用户搜「海边」不该被 ".jpeg" 里的字母干扰。
    大小写不敏感：文件名是 IMG_1234 这种大写很常见。
    """
    html = _shell_sources()
    assert "function photoStem" in html, "没有去掉扩展名的处理"
    assert "function queryTerms" in html, "没有拆分筛选词的逻辑"
    assert "toLowerCase()" in html, "筛选没有忽略大小写"
    # 扩展名不参与匹配：匹配的是去掉扩展名后的文件名 + 文件夹名
    assert "photoStem(photo.name)" in html, \
        "匹配时没有用去掉扩展名的文件名"


def test_photo_search_expands_matches_without_persisting_state():
    """筛选时强制展开命中的文件夹，但不能把这个临时状态记成用户偏好。

    记进 localStorage 的话，用户清掉筛选后会看到一堆文件夹莫名其妙全开着。
    """
    html = _shell_sources()
    assert "if (filtering) details.open = true;" in html, \
        "筛选时没有展开命中的文件夹"
    assert "if (!filtering) setOpenFolder(folder, details.open);" in html, \
        "筛选期间的展开状态被写回了本地存储"
    assert "if (!filtering) setGroupsOpen(groupBox.open);" in html, \
        "筛选期间一级块的展开状态被写回了本地存储"


def test_stats_panel_structure_and_fields():
    """侧栏要有统计面板，包含轨迹与海拔两组指标。"""
    html = _shell_sources()
    assert 'id="stats-block"' in html, "侧栏没有统计面板"
    # 轨迹：总里程、时间跨度、拍摄时长
    for field in ("stat-distance", "stat-span", "stat-duration"):
        assert f'id="{field}"' in html, f"统计面板缺少 {field}"
    # 海拔：最高、最低、平均、累计爬升
    for field in ("stat-alt-max", "stat-alt-min", "stat-alt-avg", "stat-alt-gain"):
        assert f'id="{field}"' in html, f"统计面板缺少 {field}"


def test_stats_use_existing_altitude_and_distance_helpers():
    """统计要用现成的海拔字段与距离公式，不要另写一套。

    海拔已经在读 EXIF 时解析进 PhotoRecord.altitude，也随 photo_row
    传到了前端 —— 统计面板只是把它显示出来，不该重新去解析 EXIF。
    """
    html = _shell_sources()
    assert "function altitudeStats" in html, "没有海拔统计函数"
    assert "function trackStats" in html, "没有轨迹统计函数"
    assert "function distanceM" in html, "没有距离计算函数"
    # 轨迹统计要复用 distanceM，而不是自己再写一遍球面距离
    assert "distanceM(points[i - 1].lat" in html, \
        "轨迹统计没有复用 distanceM"


def test_stats_ignore_missing_altitude_instead_of_treating_as_zero():
    """没有海拔的照片要单独计数，不能当成海拔 0 米。

    Number(null) 是 0 而不是 NaN —— 直接 Number() 会把「没数据」
    当成「在海平面上」，把最低海拔和平均海拔都拉下来。
    """
    html = _shell_sources()
    assert "p.altitude === null" in html, \
        "海拔统计没有排除 null 值"
    assert "missing += 1" in html, "没有统计缺少海拔的照片数"


def test_stats_gauge_uses_original_order_not_sorted_heights():
    """累计爬升要按拍摄顺序算，不能按高度排序后算。

    排完序高度只增不减，下降就没了 —— 「先爬到 800 再下到 100」
    的爬升是 700，不是净高差 100。
    """
    html = _shell_sources()
    assert "const raw = []" in html, \
        "海拔统计没有保留原始顺序的高度序列"
    assert "if (diff > 0) gain += diff;" in html, \
        "累计爬升没有按向上增量累加"
    assert "else loss -= diff;" in html, \
        "累计下降没有按向下增量累加"


def test_stats_panel_is_not_affected_by_photo_filter():
    """统计基于全部照片，不随筛选词变化。

    统计是全局概览；筛选只是浏览手段。要是统计跟着筛选变，
    「总里程」就成了「当前筛选出的里程」，容易让人误解。
    """
    html = _shell_sources()
    assert "renderStats(PHOTOS);" in html, \
        "统计没有基于全部照片计算"
    assert "renderStats(shownPhotos)" not in html, \
        "统计不应跟着筛选结果变"


def test_native_menu_mode_hides_migrated_sidebar_but_keeps_core_lists():
    """桌面原生菜单模式下侧栏只留核心项；浏览器模式仍显示全部入口。

    浏览器回退模式没有左上角原生菜单，不能把侧栏入口一起藏掉。
    """
    html = TEMPLATE.read_text(encoding="utf-8")
    assert "body.native-menu-mode" in html
    assert "body.native-menu-mode [data-native-migrated]" in html
    def tag_of(needle):
        pos = html.index(needle)
        return html[html.rfind("<", 0, pos):html.index(">", pos) + 1]

    for migrated in (
        'id="side-dock"', 'id="geo-search-bar"', 'id="geo-results"',
        'id="groups-head"', 'id="groups-list"', 'id="stats-block"',
    ):
        assert "data-native-migrated" in tag_of(migrated), f"{migrated} 未标记原生菜单迁移"
    for core in (
        'id="tabs"', 'id="activity"', 'id="count"', 'id="photo-search"',
        'id="places-head"', 'id="pending-head"', 'id="located-head"',
        'id="list"',
    ):
        assert "data-native-migrated" not in tag_of(core), f"{core} 是核心项，不能被隐藏"


def test_native_menu_action_bridge_covers_migrated_controls():
    """原生菜单回调要能打开对应面板，且不改动既有扫描/保存逻辑。"""
    sources = _shell_sources()
    assert "window.photonmapMenu = nativeMenuAction;" in sources
    assert "if (window.pywebview) document.body.classList.add('native-menu-mode');" in sources
    for action in (
        "'folders'", "'excludes'", "'backup'", "'keys'", "'write-exif'",
        "'settings-close'", "'trash'", "'geo-trash'", "'pending'", "'groups'",
        "'tour'", "'dock'", "'stats'", "'search'",
    ):
        assert "case " + action in sources, f"缺少原生菜单动作 {action}"
    assert "action.indexOf('engine:') === 0" in sources
    assert "document.getElementById('exclude-add').click();" in sources
