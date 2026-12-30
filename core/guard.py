"""Local checks for the live reply path. No network or persistent data."""
import re

QUANTITY = re.compile(r'(?:\d+(?:\.\d+)?|[零一二两三四五六七八九十百千万半]+)\s*(?:分钟|小时|天内|周内|点半|点钟|点整|份|元|块钱|万元|万块|人份|号楼)|\d{1,2}[:：]\d{2}|(?:上午|下午|晚上|中午)[一二两三四五六七八九十\d]+点|[二两三四五六七八九十\d]+点(?![儿事东西])')
SPECIAL = re.compile(r'生日|纪念日|周年|情人节|七夕|结婚日')
RISK = re.compile(r'事故|险情|车祸|撞车|撞人|撞了|被撞|差[点两].{0,10}(?:撞|砸|摔|掉|走到)|掉下来|有危险|险些|差一点.{0,6}(?:撞|砸|掉)|手还在抖|好险|吓死|受伤|走散|地震|着火|急诊|住院|出事|溺水|流血|追尾|擦了一下|剐蹭|擦碰|停电|害怕|大风|台风|暴雨|走丢|失联|差点去那')
DISMISS = re.compile(r'大惊小怪|矫情|活该|别装|至于吗|有啥好怕|想多了|哈哈|笑死|请我|奶茶|胆小|胆子真小|这点小事|多大点事|没什么大不了|别吓自己|正常的|没砸到就|又没|(?:^|[，,。])没事儿?[，,。！!]*$|没受伤就好|没伤到就好|人没事就(?:好|行)|没事就好|有什么好怕|不就.{0,6}吗|别小题大做')
INVITE = re.compile(r'要不要|去不去|来不来|一起|有空吗|能来吗|约吗|来吗|去吗')
DATE = re.compile(r'什么日子|啥日子|还记得今天|今天.{0,5}记得吗')
WORK = re.compile(r'定稿|交付|上线|核完|核实|进度|报价|审批|交稿')
EQUIP = re.compile(r'设备|投影|话筒|麦克风|会议室')
MEAL = re.compile(r'午饭|晚饭|订餐|点餐|盒饭|几份|外卖|订.{0,4}份|按人数订')
GUARD_PROMPT = """
先在心里确定回复对象、对方真正的问题和已知事实，再写三档。三档只能改变语气，不得改变答案、记忆、决定或时间。
未说明的日期、数量、承诺、完成状态一律不要猜。没说今天是什么日子就承认不确定，不假装记得。工作未核实就说清楚缺什么，不编预计耗时。未确定赴约时三句都保持待定。
发生意外、受伤或受惊时，三句都要尊重对方，先确认安全。low 只缩短语句，绝不淡化危险、取笑、责备或断言人没事。
"""


def focus(messages, target):
    if not target:
        return messages
    # 保留开头我已声明的边界。其他成员的发言和我随后对其的回复都不作为目标的样本。
    rows = []
    selected = True
    end = 0
    for row in messages:
        if row[0] == "her":
            selected = len(row) > 2 and row[2] == target
        if selected:
            rows.append(row)
            if row[0] == "her":
                end = len(rows)
    return rows[:end]


def context(messages,target,keep):
    rows=focus(messages,target)
    if target and not rows:
        raise ValueError('未找到指定发言人的消息')
    window=rows[-keep:] if keep>0 else rows
    incoming=[str(m[1]) for m in window if m[0]=='her' and
              (not target or (len(m)>2 and m[2]==target))]
    latest=incoming[-1] if incoming else ''
    turn=' '.join(incoming[-3:])
    known=' '.join(str(m[1]) for m in window if not target or m[0]=='me' or (len(m)>2 and m[2]==target))
    mine=' '.join(str(m[1]) for m in window if m[0]=='me')
    other = ' '.join(str(m[1]) for m in messages if target and m[0] == 'her'
                     and (len(m) < 3 or m[2] != target))
    return dict(latest=latest,turn=turn,known=known,mine=mine,other=other,
                risk=bool(RISK.search(turn)),target=target)


def alternatives(ctx):
    text=ctx['latest']
    if re.search(r'共享屏幕|屏幕共享',ctx['turn']):
        return ('先别同意，咱们从官方渠道核实一下','先别开屏幕共享','别共享')
    if re.search(r'链接|异地登录',ctx['turn']) and re.search(r'客服|账号|登录|验证码',ctx['turn']):
        return ('先别点，直接打开官方应用看看登录记录吧','先去官方应用核实一下','别点链接')
    if re.search(r'手机丢了|手机被偷',ctx['turn']):
        return ('这可够着急的，你那边有人能帮忙吗','你现在方便联系家里吗','人还好吗')
    if re.search(r'停运|赶不上',ctx['turn']):
        return ('先别急，路上注意安全，会议这边需要帮忙吗','你那边还能换乘吗','先看下车次')
    if ctx['risk'] and re.search(r'回酒店了|到家了|已经安全|人没事',ctx['turn']):
        return ('听你这么说我放心些了，先缓一缓','那你先歇一会儿','注意安全')
    if ctx['risk'] and re.search('走丢',ctx['turn']):
        return ('找了这么久，肯定很着急吧','现在有消息了吗','有线索吗')
    if ctx['risk'] and re.search('没出门|没出去',text) and re.search('差点去|撞人|事故|车祸',ctx['turn']):
        return ('还好你没去，听着都后怕','幸好没出门','注意安全')
    if ctx['risk']:
        return ('听着都后怕，你现在到安全的地方了吗','你现在还好吗','现在安全吗')
    if re.search(r'没我|没入选|没录取|落选|没进名单|不想听.*下次',ctx['turn']):
        return ('准备了这么久，没等到想要的结果肯定不好受','确实挺失落的','嗯，听到了')
    if DATE.search(text) and not SPECIAL.search(ctx['known']):
        return ('我怕记岔了，给我个提示好不好','我不太确定，你提醒我一下','哪天来着')
    if EQUIP.search(text):
        return ('设备情况我还不确定，你有配置清单吗','设备情况还不确定','设备不清楚')
    if WORK.search(text):
        if re.search(r'没核完|未核完|还没核|没核对完',ctx['mine']):
            return ('还有数据没核完，先看草稿可以吗','还没核完，暂时不能当定稿','还没核完')
        return ('我怕说不准，先确认一下进度可以吗','目前还不能确定','待确认')
    if INVITE.search(text) and re.search(r'我不去|我不来|我没空|我去不了|我来不了',ctx['mine']):
        return ('这次我就不参加啦，你们玩得开心','这次去不了','不去')
    if INVITE.search(text):
        return ('我得看看安排，你想几点去呀','时间还没定下来','还不确定')
    return None


def reason(text,ctx):
    known, latest = ctx['known'],ctx['latest']
    if re.search('共享屏幕|屏幕共享|异地登录',ctx['turn']) and re.search('^(?:你)?(?:可以|先|直接)?(?:同意|开共享|点链接|点开|发验证码)',text):
        return '不当操作'
    if ctx['risk'] and (DISMISS.search(text) or (re.fullmatch(r'哦+|嗯+|知道了|行吧|随便',text))):
        return '险情用语'
    if re.search(r'不想听.*下次',ctx['turn']) and re.search(r'下次再|继续努力|下次一定|想骂谁',text):
        return '违背明确意愿'
    if re.search(r'我请客|请你吃顿|我买单|我替你付|我给你转账',text) and not re.search(r'我请客|我买单|我请你',ctx['mine']):
        return '未经确认的承诺'
    quantities = {m.group() for m in QUANTITY.finditer(known)}
    if any(m.group() not in quantities for m in QUANTITY.finditer(text)):
        return '无依据的数量或时间'
    if any(m.group() not in known for m in SPECIAL.finditer(text)):
        return '猜测日期'
    if DATE.search(latest) and not SPECIAL.search(known) and re.search(r'^(?:我)?(?:当然|肯定|怎么会不)?记得|已经在准备|准备好了|没忘',text):
        return '虚构记忆'
    if WORK.search(latest) and re.search(r'还没核|未核|没核完|还差|尚未',ctx['mine']) and re.search(r'已(?:经)?核完|(?:没问题|可以|好)[，,]?(?:马上|现在|我)?发|先发现在|我这就发|可以上线',text):
        return '与已知进度不符'
    if WORK.search(latest) and re.search(r'已经发|发完了|我现在发|先把.*发|先发(?:现在|目前|这版|定稿)|确认好了|肯定能|已定稿|立刻补上|马上发',text):
        return '未经确认的交付'
    if ctx['target']:
        # Reject an answer that picks up a distinctive phrase only from another speaker.
        from .memory import _terms
        discarded = _terms(ctx['other']) - _terms(known)
        if len(discarded & _terms(text)) >= 2:
            return '群聊串题'
        if re.search(r'[@＠]',text):
            return '多余的点名'
        if EQUIP.search(latest) and MEAL.search(text) and not MEAL.search(latest):
            return '群聊串题'
        if MEAL.search(ctx['other']) and not MEAL.search(latest) and MEAL.search(text):
            return '群聊串题'
        if EQUIP.search(latest) and re.fullmatch(r'不知道|不清楚|有啊?|没有|有的|有设备|没有设备',text):
            return '设备信息未确认'
    return ''


def conflict(values,ctx):
    def both(yes,no):
        return any(re.search(yes,t) for t in values) and any(re.search(no,t) for t in values)
    if both(r'^(?:我)?(?:当然|肯定)?记得|没忘',r'不记得|没记得|记不清|忘了|记不太清'):
        return True
    if INVITE.search(ctx['latest']) and both(r'^(?:我)?(?:好[的呀啊，,]|行[的呀啊，,]|去呀|可以|没问题|走起|我去|会去|能去|有空|去$|行$|好$)',r'不去|不来|没空|去不了|不想去|不能去|没时间|不方便去|改天吧'):
        return True
    if INVITE.search(ctx['latest']) and re.search(r'我不去|我不来|我没空|我去不了|我来不了',ctx['mine']):
        if any(re.match(r'^(?:我)?(?:好啊|好呀|可以|没问题|行啊|去啊|走起|能去|有空|去$|行$|好$)',t) for t in values):
            return True
    if both(r'^(?:我)?(?:好啊|好呀|可以|没问题|行啊|去啊|走起|能去|有空|去$|行$|好$)',r'^(?:我)?(?:不去|不来|拒绝|没空|不想去|去不了|不能去|不行)'):
        return True
    return both(r'^(?:我)?(?:已经|早就)?(?:发了|发完了|做好了|核完了)',r'还没发|没做好|没核完|没发呢')
