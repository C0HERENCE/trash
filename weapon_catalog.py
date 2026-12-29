"""营地经典、团竞回放资源表中的武器和投掷物。按型号去重，保留自填名称。"""

WEAPON_GROUPS = {
    "突击步枪": ["AKM", "M16A4", "SCAR-L", "M416", "GROZA", "AUG", "QBZ", "M762", "Mk47",
                "G36C", "AC-VAL", "蜜獾", "Famas", "ACE32", "ARX", "赤霄", "AN94-G"],
    "冲锋枪": ["UZI", "UMP45", "Vector", "汤姆逊", "野牛", "MP5K", "AKS-74U", "JS9", "MP7", "P90"],
    "狙击枪": ["Kar98K", "M24", "AWM", "Win94", "莫辛纳甘", "AMR", "M200", "SVD", "AS50",
              "李-恩菲尔德", "黑刃电磁狙击步枪"],
    "射手步枪": ["SKS", "VSS", "Mini14", "Mk14", "SLR", "QBU", "M417", "MK20-H", "M1加兰德", "MK12"],
    "霰弹枪": ["S686", "S1897", "S12K", "DBS", "AA12-G", "M1887", "SPAS-12", "短管霰弹枪"],
    "轻机枪": ["M249", "DP-28", "MG3", "PKM", "MG-36", "M338", "97MG"],
    "手枪": ["P92", "P1911", "R1895", "P18C", "R45", "蝎式", "沙漠之鹰", "TMP-9", "双持巨蟒", "F57"],
    "弓弩": ["十字弩", "战术弩", "爆炸猎弓", "燃点复合弓", "破击弓"],
    "近战与盾牌": ["拳头", "大砍刀", "撬棍", "镰刀", "平底锅", "拳击手套", "麦麦脆汁鸡腿", "龙枪",
                  "鸡腿", "大漠双刀", "烤羊腿", "突击盾牌"],
    "投掷物": ["震爆弹", "烟雾弹", "燃烧瓶", "破片手榴弹", "电磁脉冲手雷", "铝热弹", "彩烟弹",
              "追踪手雷", "绚彩炸弹", "变质鱼罐头"],
    "特殊武器与发射器": ["加特林固定机枪", "M79烟雾榴弹发射器", "电击枪", "轻型迫击炮", "和平使者",
                       "MGL空爆榴弹发射器", "车载电击枪", "激光肩炮", "爆破肩炮", "手炮", "光炮",
                       "信号枪", "召回信号枪", "烟花加特林"],
}

# 英文名仅用于选项显示和搜索，保存与匹配仍使用营地原名。
WEAPON_LABELS = {
    "突击步枪": "Assault rifles", "冲锋枪": "Submachine guns", "狙击枪": "Sniper rifles",
    "射手步枪": "Marksman rifles", "霰弹枪": "Shotguns", "轻机枪": "Light machine guns",
    "手枪": "Pistols", "弓弩": "Bows and crossbows", "近战与盾牌": "Melee weapons and shields",
    "投掷物": "Throwables", "特殊武器与发射器": "Special weapons and launchers",
    "蜜獾": "Honey Badger", "赤霄": "Chixiao", "汤姆逊": "Thompson", "野牛": "Bizon",
    "莫辛纳甘": "Mosin-Nagant", "李-恩菲尔德": "Lee-Enfield", "黑刃电磁狙击步枪": "Black Blade Railgun",
    "M1加兰德": "M1 Garand", "短管霰弹枪": "Sawed-Off", "蝎式": "Skorpion",
    "沙漠之鹰": "Desert Eagle", "双持巨蟒": "Dual Pythons", "十字弩": "Crossbow",
    "战术弩": "Tactical Crossbow", "爆炸猎弓": "Explosive Hunting Bow",
    "燃点复合弓": "Incendiary Compound Bow", "破击弓": "Breaching Bow",
    "拳头": "Fists", "大砍刀": "Machete", "撬棍": "Crowbar", "镰刀": "Sickle",
    "平底锅": "Frying Pan", "拳击手套": "Boxing Gloves", "麦麦脆汁鸡腿": "McCrispy Drumstick",
    "龙枪": "Dragon Spear", "鸡腿": "Chicken Drumstick", "大漠双刀": "Desert Twin Blades",
    "烤羊腿": "Roast Leg of Lamb", "突击盾牌": "Assault Shield", "震爆弹": "Stun Grenade",
    "烟雾弹": "Smoke Grenade", "燃烧瓶": "Molotov Cocktail", "破片手榴弹": "Frag Grenade",
    "电磁脉冲手雷": "EMP Grenade", "铝热弹": "Thermite Grenade", "彩烟弹": "Colored Smoke Grenade",
    "追踪手雷": "Homing Grenade", "绚彩炸弹": "Rainbow Bomb", "变质鱼罐头": "Spoiled Canned Fish",
    "加特林固定机枪": "Mounted Gatling Gun", "M79烟雾榴弹发射器": "M79 Smoke Launcher",
    "电击枪": "Stun Gun", "轻型迫击炮": "Light Mortar", "和平使者": "Peacemaker",
    "MGL空爆榴弹发射器": "MGL Airburst Launcher", "车载电击枪": "Vehicle Stun Gun",
    "激光肩炮": "Shoulder Laser Cannon", "爆破肩炮": "Shoulder Blast Cannon",
    "手炮": "Hand Cannon", "光炮": "Light Cannon", "信号枪": "Flare Gun",
    "召回信号枪": "Recall Flare Gun", "烟花加特林": "Fireworks Gatling Gun",
}


def weapon_display_name(name):
    return WEAPON_LABELS.get(name, name)


_MODELS = {name.casefold(): name for group in WEAPON_GROUPS.values() for name in group}
_SUFFIXES = ("突击步枪", "冲锋枪", "狙击枪", "射手步枪", "霰弹枪", "轻机枪", "手枪")


def weapon_model(name):
    """营地全名和输入型号共用同一种写法。只去掉完整类别后缀，避免 M24 命中 M249。"""
    name = (name or "").strip()
    if name.casefold() in _MODELS:
        return _MODELS[name.casefold()]
    for suffix in _SUFFIXES:
        if name.endswith(suffix):
            model = name.removesuffix(suffix).strip()
            if model:
                return _MODELS.get(model.casefold(), model)
    return name


def weapon_tokens(text):
    names = {}
    for word in text.replace("，", ",").split(","):
        model = weapon_model(word)
        if model:
            names.setdefault(model.casefold(), model)
    return list(names.values())
