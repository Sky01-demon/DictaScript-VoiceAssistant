"""Closed, local-only replies to short greetings. No capture or UI actions."""
from __future__ import annotations

import re


_GREETING = re.compile(
    r'(?:嗨|喂|嘿|哈喽|你好|您好|在吗|在不在|你在吗|你在不在|你还在吗|'
    r'听得到吗|听得见吗|能听到吗|能听见吗|你能听到我(?:说话)?吗|你能听见我(?:说话)?吗|hello|hi)',
    re.I,
)
_ADDRESS = r'(?:小[\u4e00-\u9fff]{1,2}|助手|语音助手|dictascript)'

# Positive, whole-utterance language cues only. Never send screenshots, a list
# of controls or a previous turn to the text endpoint just to answer a question.
_QUESTION = re.compile(
    r'^(?:请问|请你?|麻烦你?|我想知道|能不能|能否|你能不能|你能|帮我|给我|你){0,4}'
    r'(?:什么是|为什么|谁是|如何|怎样|怎么才能|怎么理解|怎么用|解释一下|介绍一下|介绍下|'
    r'讲解一下|讲一个|讲个|说一个|说个|科普一下|请教一下|举个例子|回答一下|'
    r'写(?:一段|一个|一篇|一首|个|一封|一份)|翻译(?:一下|成|这句话|下面)|'
    r'.{1,32}(?:是什么意思|是什么原理|是什么区别|有什么区别|是什么|有什么用|有什么好处|怎么算|怎么写|用英语怎么说)[？?。！!]?$)')
_SCREEN = re.compile(r'屏幕|看屏|画面|桌面|截图|录屏|窗口|浮窗|小窗|光标|指针|鼠标|界面|当前页|这个页|这个表|'
                     r'这[个张份条段里]|那个|正在显示|选中|高亮|附件|剪贴板|刚才|上面|下面的|看到|看一下|'
                     r'帮我(?:点|按|打开|关|发|输|填|操作)|微信|点开|点击|输入|粘贴|按下|发送|回车|截取|上传|下载|'
                     r'然后|接着|并且|再帮我|://|[A-Za-z]:[\\/]|[\r\n]')


# Same local web-search gate as router.route_fast so text_question never steals a local search.
_LOCAL_SEARCH = re.compile(r"^(?:在)?(?:网上|网页|百度|必应|谷歌)?\s*(?:搜索|搜一下|搜一搜|搜|查一下|查一查)\s*[：:]?\s*(.{1,160})$")


def text_question(text: str) -> bool:
    if not isinstance(text,str) or not 3 <= len(text) <= 2048:
        return False
    from router import dictation_text
    if dictation_text(text) is not None:
        return False
    m_search = _LOCAL_SEARCH.match(text.strip())
    if m_search:
        term = m_search.group(1).strip()
        if term and not re.fullmatch(r"什么|啥|怎么|哪里|多少", term) and not re.search(r"文件|窗口|应用|文件夹|记录|日志", term):
            return False
    cleaned = re.sub(r'[ \t，,]+','',text.strip())
    return not _SCREEN.search(cleaned) and bool(_QUESTION.match(cleaned))


def read_only_request(text: str) -> bool:
    """A literal observation-only request never authorizes a desktop action."""
    if not isinstance(text, str):
        return False
    return bool(re.search(
        r'(?:只|仅)(?:需|要|用)?(?:看|查看|观察|读取|读屏|分析|回答|总结|读模式)|'
        r'(?:不要|禁止|不许|不用)(?:操作|修改)(?:电脑|桌面|文件|屏幕)|'
        r'\b(?:read[- ]only|observe only|do not (?:click|type|modify|interact))\b', text, re.I))


def feedback(text: str) -> str | None:
    """A correction, complaint, or user taking over is not a new desktop task."""
    if not isinstance(text, str) or len(text) > 180:
        return None
    s = re.sub(r'[\s,，。!！?？~～、]+', '', text)
    if re.match(r'^(?:请你?|现在|你|帮我|给我)*(?:输入|打字|写入|键入|发给|发送|搜索|复制文字|粘贴|翻译)',s):
        return None
    if (re.match(r'^(?:那|行吧|好吧|算了|还是|这个|这次|让)*(?:我自己|我手动|我来)(?:来|操作|点|关|处理|弄|看|试|做|吧|去|$)',s)
            or re.search(r'(?:不要|别)再?(?:帮我)?(?:点了|操作了|动了|继续了)|我手动关|让我自己来',s)):
        return '好的，你来操作。我不会重放刚才的步骤。'
    if (re.search(r'没让你复制|不是复制|我没(?:有)?说让你|(?:没有|没能|没)(?:帮我)?(?:点到|点上|点好|做到|实现|能实现|关掉|抓到|提取到)|(?:你|这个|还是|又|也|什么都)(?:做不到|点不到|关不掉|没做到)|不要有这.{0,2}上限|不要有上限',s)
            or re.fullmatch(r'(?:你|再|帮我|请你)*(?:记住|记一下|记得|记录一下).{0,50}(?:没|不|优化|改进|问题|错误|失败).{0,30}',s)):
        return '上一步没有确认完成，我已停止。请直接说新的目标，不会自动再点或打开记事本。'
    if re.fullmatch(r'(?:我|你|那|请你?|现在|需要|帮我|想让|让|先|嗯|呃|给我){0,9}(?:把|将)(?:这个|那个|这|那|它)',s):
        return '还没听完整。请说出要操作的对象和动作。'
    return None


def manual_prompt(text: str) -> str | None:
    """No screen planning or clicks for an allow/authorization prompt."""
    if not isinstance(text,str) or len(text)>140:
        return None
    s=re.sub(r'[\s，,。.!！?？“”「」\'"、]+','',text)
    if re.match(r'^(?:现在|帮我|请你?|你)*(?:输入|打字|写入|键入|搜索|翻译|复制|发送|发给)',s):
        return None
    if (re.search(r'(?:点(?:击|一下|按)?|按下?|选择|单击|同意)(?:一下)?(?:那个|这个|始终|本次|仅本次|绿色的?|蓝色的?){0,2}(?:允许|授权|同意授权)',s)
            or re.search(r'(?:授权|权限).{0,8}(?:弹窗|提示|请求|允许)|(?:弹窗|弹框).{0,10}(?:权限|授权|允许)',s)):
        return '这是权限选择，请你核对网站和权限后手动决定。我没有点击，也不会继续上次的操作。'
    if (re.search(r'弹窗|弹框|弹出窗口',s) and re.search(r'关|取消|移除|去掉|点掉',s)
            and not re.search(r'你这个弹窗|你的弹窗|助手的弹窗',s)):
        return '请先手动关闭弹窗；若是网站权限请求，请自行决定允许或拒绝。不会点击底下的页面。'
    return None


def reply(text: str) -> str | None:
    note = feedback(text) or manual_prompt(text)
    if note:
        return note
    # The fast router contains both literal commands and short spoken variants.
    # Never feed a leading prohibition to a substring matcher or a model. Keep
    # the anchor: a quoted phrase, dictation or a positive command with an
    # explicit scope (关闭当前标签页不要关闭整个窗口) is not a prohibition.
    if isinstance(text, str) and re.match(
            r'^(?:嗯|哦|呃|麻烦你?|请你?|帮我|给我|你|现在|先|暂时|我){0,8}'
            r'(?:别|勿|不要|不用|不必|不许|不准|禁止|不想|不需要|不可以|不能)(?:再|去)?'
            r'.{0,36}(?:截图|截屏|截取|刷新|重载|重新加载|切换|新建|打开|关闭|关掉|退出|后退|返回|前进|'
            r'画|清除|放大|缩小|移动|拖动|点击|单击|双击|点开|滚动|搜索|保存|输入|按|发送|提交|支付|删除|清空|复制|粘贴)',
            re.sub(r'[\s，,。!！?？、]+', '', text)):
        return '没有执行操作。需要继续时，请直接说出要做的动作和目标。'
    if not isinstance(text, str) or not text or len(text) > 36:
        return None
    s = re.sub(r'[\s,，。!！?？~～、]+', '', text)
    # Feedback on a wrong target is not permission to choose another. Keep it
    # out of both the screen planner and the ASR correction model.
    if re.fullmatch(r'(?:刚才|你|又|你刚才|这次|你这次){0,3}(?:点错了?|点的?不对|选错了?|点错地方了?|点错群了?|不是这个|不是那个)(?:再?换一?个|换另一个|重来|怎么办|吧|啊)?', s):
        return '已停止，没有再点。请说出正确的完整名称，例如“点开左侧的项目讨论群”。'
    if re.fullmatch(r'(?:你|你刚才)?(?:这个|刚才)?(?:抓|抓取|采集|提取|记录)(?:的)?(?:是|只有|就)(?:一|1)个(?:标题)?(?:吗|嘛|么|啊)(?:大哥)?', s):
        return '我不能凭一次打开记事本就确认抓到了几个标题。请查看导出结果；没有核实前我不会切换标签页。'
    if re.fullmatch(r'(?:微信|几乎微信|(?:想|我想)?(?:请你?|帮我|你|现在)*打开信)', s):
        return '你是要打开微信吗？请说“打开微信”；如果已经在登录窗口，请说“点击进入微信”。'
    if re.fullmatch(r'(?:现在|你|请你?|帮我)*(?:打开|启动|运行)(?:影刀|引刀|引到|影刀RPA)',s,re.I):
        return '暂时无法核实这个应用的启动路径。请手动打开，我不会按近音猜点桌面图标。'
    if re.fullmatch(r'(?:你|你现在|助手|语音助手|请问你)?(?:能做什么|会什么|会做什么|能干什么|会些什么|有哪些功能|有什么功能|能帮我做什么|都能做什么|指令示例|常用指令)',s):
        return ('可以直接说：\n浏览器：“把浏览器前置”“关掉这个标签页”“网页滚到底部”。\n'
                '购物：“点击差评”“评论区滚到底部”“提取当前网页商品信息到桌面表格”。\n'
                '多件商品：“逐个采集当前页商品详情到桌面表格”。先预览，确认后联网读取最多 10 个公开详情页。\n'
                '记录：“提取当前网页标题写入记事本”“采集当前网页到桌面的表格”。\n'
                '应用：“打开 Excel”“打开 WPS 表格”“调出画布”“最大化微信”。\n'
                '复用：“把刚才的操作存为脚本”。要串起多条指令，先点“录制脚本”。\n'
                '助手：“把悬浮球移到右下角”“画一只鸭子”“去掉这只鸭子”。\n'
                '说“我自己来”可结束刚才的话题。')
    if re.fullmatch(r'(?:请你?|你|帮我|给我|现在)*(?:关掉|关闭|退出)微信', s):
        return '只想收起微信，请说“最小化微信”。如需关闭前台主窗口，请说“关闭微信窗口”。退出账号请自行处理。'
    if _GREETING.fullmatch(s) or re.fullmatch(
            rf'(?:{_ADDRESS}(?:你好|您好|早上好|在吗|你在吗|听得到吗|你在不在)|(?:你好|嗨|哈喽){_ADDRESS})', s, re.I):
        return '我在，请说。'
    if re.fullmatch(rf'(?:{_ADDRESS})?(?:你是谁|你叫什么(?:名字)?|你是干[嘛啥]的|你是什么助手|介绍一下你自己)',s,re.I):
        return '我是 DictaScript 语音助手，可以帮你操作窗口、打开微信会话，也可以读屏回答问题。'
    if re.fullmatch(r'(?:你这个|这|怎么|为什么)?(?:还|还是|并)?(?:没(?:有)?|不是|没能)(?:变成|切到|切换到)?全屏(?:呢|啊)?',s):
        return '没有再次操作窗口。要让微信占满工作区，可以说“最大化微信”。'
    return None
