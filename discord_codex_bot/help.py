"""The single source for what this Bot can do, in two renderings: the detailed member guide
behind /<prefix>-help (explanations and worked examples) and the compact sheet injected into the
model's prompt so it can describe itself truthfully. Command names and parameters come from the
registered command tree; the prose here is keyed by command suffix, and a test insists the two
sets match exactly — add a command without a guide entry (or the reverse) and CI fails, which is
how this file is kept honest as features land."""

from __future__ import annotations

from collections.abc import Collection, Iterable

from .backends import BACKEND_LABELS, LOCAL, OPENROUTER, ORCAROUTER, ROUTER_LABELS

# suffix -> (what it does, worked examples). "{p}" is the command prefix.
COMMAND_GUIDE: dict[str, tuple[str, list[str]]] = {
    "": (
        "問問題。可附一張圖或一份檔案（PDF／文字／程式碼，Bot 會讀內容）、選推理強度、"
        "或用 new 忽略之前的對話從頭開始。"
        "回覆會引用你的問題；同一頻道的下一題預設會接續上一段對話。",
        [
            "/{p} prompt:幫我解釋量子糾纏，三句話",
            "/{p} prompt:這張圖裡是什麼遊戲 image:（附上圖片）",
            "/{p} prompt:幫我看這份合約有沒有坑 image:（附上 PDF）",
            "/{p} prompt:再來一題 effort:High",
            "/{p} prompt:換個話題 new:True",
        ],
    ),
    "-help": ("列出所有指令的說明與範例（就是這一頁）。", ["/{p}-help"]),
    "-status": (
        "看你目前的設定（會走哪個模型與強度、個人風格、下一句會不會接續上一段對話、"
        "記憶用量）和系統狀態（各後端與功能是否可用）。只有你看得到。",
        ["/{p}-status"],
    ),
    "-model": (
        "選你要用的模型：provider（{providers}）"
        "→ model（打字會自動篩選{free_menu}）→ effort（這個模型的預設"
        "強度）。只選 provider 就用它的預設模型（沒有預設模型的來源要選 model）；"
        "全部留空＝"
        "查看目前設定；clear 回到伺服器預設（{default}）。換模型後下一題會新開對話。"
        "Antigravity 的 Claude 強度最高到 High，"
        "Gemini 可到 Extra high；選超過上限的強度時用該模型的最高強度。",
        [
            "/{p}-model provider:Codex（只選來源：用 Codex 的模型）",
            "/{p}-model provider:Antigravity model:gemini-helium effort:Medium",
            "/{p}-model provider:OpenRouter model:gemma（打幾個字就會出現候選）",
            "/{p}-model（留空：看目前用什麼）",
            "/{p}-model clear:True",
        ],
    ),
    "-style": (
        "設定你個人的回覆風格，會覆蓋伺服器預設。風格與人設是兩個獨立設定："
        "設風格不會換掉角色，要不帶角色的版本請用 persona:關閉人設。"
        "長一點的風格用 upload:True 傳一個 .md 檔（UTF-8、上限 4000 字）。"
        "留空＝查看；clear 清除回到預設。",
        [
            "/{p}-style text:條列、少於 100 字、用英文",
            "/{p}-style upload:True（開視窗上傳 .md）",
            "/{p}-style persona:關閉人設",
            "/{p}-style（留空：看目前風格與人設）",
            "/{p}-style clear:True",
        ],
    ),
    "-persona": (
        "管理員限定。查詢／上傳／還原全伺服器共用的人設與預設輸出風格。"
        "上傳開一個視窗，人設與風格各一個 .md（UTF-8、上限 20000 字），只傳一個也可以；"
        "被換掉的舊版會先存進備份。人設是對話開始時載入的，所以一改就會讓所有進行中的"
        "對話串重新開始。",
        [
            "/{p}-persona（查詢目前用的是上傳版還是預設）",
            "/{p}-persona action:上傳",
            "/{p}-persona action:還原人設為預設",
        ],
    ),
    "-remember": (
        "叫 Bot 記住一件事。scope 選「個人」只對你有效、「伺服器」這裡所有人都適用；"
        "name 是短標題（之後用它刪除），text 是內容。Bot 在對話中也會自己記下你說的長期偏好。",
        [
            "/{p}-remember scope:個人 name:拉麵 text:我最愛豚骨拉麵，不吃香菜",
            "/{p}-remember scope:伺服器 name:開團時間 text:每週五晚上九點開團",
        ],
    ),
    "-forget": (
        "刪除一則長期記憶：選 scope 後從 name 選單選取，可打字篩選。"
        "追蹤與提醒另存，#編號不是記憶名稱；取消請用 /{p}-track cancel:編號"
        " 或 /{p}-remind cancel:編號。刪除記憶不會清除舊對話脈絡"
        "（重開對話用 /{p}-reset）。",
        ["/{p}-forget scope:個人 name:拉麵"],
    ),
    "-memory": (
        "列出 Bot 記得的事（含封存，個人＋伺服器）；scope 可只看其中一層。只有你看得到。"
        "「（推測）」開頭的是每週從你的對話推測的，不對可以用 /{p}-forget 刪掉。",
        ["/{p}-memory", "/{p}-memory scope:伺服器"],
    ),
    "-reset": (
        "忘掉你在這個頻道的對話脈絡，下一題從頭開始（記憶不會被刪）。"
        "之前的頻道訊息不再自動帶入，但你開口要求時 Bot 仍查得到。",
        ["/{p}-reset"],
    ),
    "-summary": (
        "摘要這個頻道最近的對話：重點、結論、待辦、誰說了什麼。預設最近 100 則，可改則數或改成"
        "最近幾小時；focus 可指定特別想知道的事。結果公開貼在頻道，不會混進你自己的對話。",
        [
            "/{p}-summary",
            "/{p}-summary count:300",
            "/{p}-summary hours:12 focus:有沒有人約時間",
        ],
    ),
    "-remind": (
        "設定提醒：到時 Bot 會在這個頻道 @你。時間可以寫相對（30分鐘後、2小時後、3天後）、"
        "今天／明天／後天加時間（明天 9:30、後天下午3點、21:00）、或日期（9/15 14:30）。"
        "who 可以指定要 @ 的人（留空＝提醒自己）。留空列出你的提醒，cancel 加編號取消。"
        "直接用講的也行：跟前輩說「明天九點提醒我倒垃圾」「把那個提醒取消」，它會自己設／取消並回報編號；"
        "講的可以一次 @ 好幾個人（「星期六中午提醒我和 @小明 @小華 去試吃」），"
        "到時一則訊息一起 @。",
        [
            "/{p}-remind when:30分鐘後 text:去收衣服",
            "/{p}-remind when:明天 20:00 text:開團囉 who:@小明",
            "/{p}-remind when:明天 9:30 text:開會前先看簡報",
            "/{p}-remind（留空：列出你的提醒）",
            "/{p}-remind cancel:3",
        ],
    ),
    "-track": (
        "追蹤 YouTube 頻道、Twitch 頻道、X 帳號、露天賣場，或任何網頁（網頁會以「出現沒看過的連結」"
        "當作新內容，例如官網的最新消息頁）。露天賣場會逐件讀商品名；直接追蹤整個賣場，"
        "追蹤條件寫想要的東西和它在品名裡可能的各種寫法（例：rurudo／るるど／露露多），比賣場搜尋準。建立後就開始運作：只看建立之後的新內容，"
        "符合條件才在頻道 @你，不符合的完全安靜。"
        "留空列出你的追蹤，cancel 加編號取消，log 加編號看它最近判斷了什麼、為什麼——"
        "判斷紀錄只有你自己看得到，不會貼到頻道。"
        "新增、查看、改判斷頻率、取消都可以直接跟 Bot 說（@Bot 用講的就行）；"
        "預設只 @ 你，明講要一起通知誰就會加上那些人。"
        "來源本身照常定期抓，但每個追蹤預設每 60 分鐘才讓 AI 判斷一次，說一聲就能改；"
        "也可以改成每天固定時間判斷（台灣時間，最多 6 個，例如 12:01 和 20:01），"
        "通知就集中在那幾個時間。",
        [
            "/{p}-track source:https://www.youtube.com/@HoushouMarine",
            "/{p}-track source:https://www.twitch.tv/chibidoki interest:重大公告或特別企劃",
            "/{p}-track source:https://x.com/YuGiOh_OCG_INFO interest:新卡情報",
            "/{p}-track source:https://x.com/YuGiOh_OCG_INFO times:12:01,20:01",
            "/{p}-track source:https://www.ruten.com.tw/store/ykohmkphilip/"
            " interest:rurudo（るるど）的新品",
            "/{p}-track（留空：列出你的追蹤）",
            "/{p}-track log:1",
            "/{p}-track cancel:1",
        ],
    ),
    "-wish": (
        "開始一段許願對話：寫下想要的功能，Bot 會追問需求、評估技術可行性、必要時提出替代方案，"
        "等你確認摘要後記錄願望。回覆 Bot 的回答（或之後在同一頻道 @Bot）即可接著討論；"
        "開發者更新進度時會通知你，也可以在許願對話中請 Bot 撤回自己的願望。",
        ["/{p}-wish 需求:每天早上整理我追蹤頻道的新影片", "/{p}-wish 需求:撤回我的願望 #3"],
    ),
    "-wishes": (
        "列出這個伺服器還沒結案的願望；「只看我的」可只列自己的。許願用 `/{p}-wish`。",
        ["/{p}-wishes", "/{p}-wishes 只看我的:True"],
    ),
    "-linkclean": (
        "設定「連結洗參數」：全部清洗（預設；整則訊息連同文字換成乾淨版，不適合重發的保留原文、在下面補乾淨連結）、"
        "只清洗純連結（只換純連結訊息，帶文字的不動也不補連結；Bot 沒有刪訊息權限時就什麼都不做）、"
        "全關。選填的「x多圖分頁」管 X 貼文混有影片或 GIF、"
        "且圖片和影片合計超過 10 個時的連結（這種貼文一個預覽最多 10 個；全是圖片的貼文"
        "一個連結就有全部圖片，不分頁）："
        "補齊 Bot 換的連結（預設；Bot 換成 vxtwitter 的連結會給每一頁 /p1、/p2…）、"
        "也補成員貼的 vxtwitter／fixvx 連結（成員自己貼的連結不動，Bot 在下面補上第 2 頁之後）、"
        "關閉（每則貼文一個連結）。一則訊息超過 5 個連結時多的頁移到下一則，"
        "Bot 最多發 3 則，再多的頁不發。"
        "查詢會顯示目前設定。只有伺服器主人、管理員或被特別列出的人能用。",
        [
            "/{p}-linkclean 查詢",
            "/{p}-linkclean 只清洗純連結",
            "/{p}-linkclean 全關",
            "/{p}-linkclean x多圖分頁:也補成員貼的 vxtwitter／fixvx 連結",
        ],
    ),
    "-embedfix": (
        "開關「預覽修正」：預設開啟。貼 X、Threads、TikTok、Pixiv、Tumblr、Facebook 的貼文連結時，"
        "Bot 會換成能讓 Discord 直接預覽影片和圖片的版本"
        "（vxtwitter 或 fixupx、vxthreads、tnktok、phixiv、tpmblr、facebed），點進去仍會回到原站；"
        "換之前會先確認那個版本真的有影片或圖片，沒有就維持原連結；Pixiv 的 R-18 作品和 X 標為"
        "敏感的貼文會用 ||暴雷|| 包住讓預覽打碼。投遞方式跟著「連結洗參數」走。"
        "只有伺服器主人、管理員或被特別列出的人能用。",
        ["/{p}-embedfix 查詢", "/{p}-embedfix 關閉", "/{p}-embedfix 開啟"],
    ),
    "-agent": (
        "交辦任務：每個人有一台專屬的 Linux 虛擬電腦，Bot 在裡面自己寫程式、裝套件、上網找資料、"
        "操作瀏覽器，一步一步做到完成，再把結果和檔案貼在頻道並通知你。"
        "進行中的訊息會顯示目前的動作、執行了多久和最後幾行輸出，按 ❌ 或用 /{p}-stop 可以停止。"
        "可以附一個 50 MB 以內的檔案，任何格式都行。做好的檔案會附在頻道，"
        "整個網站或資料夾會打包成 zip。"
        "工作區的檔案、裝好的套件和筆記會留到下一個任務，"
        "上限 10 GB；reset 會先全部清空。每人一次一個任務，全部最多同時兩個，其餘排隊。"
        "虛擬電腦能連外網，會留下連線紀錄（時間、成員、目的地）；不要把密碼或金鑰交給它。",
        [
            "/{p}-agent 任務:把這個 CSV 依月份加總，畫成長條圖 檔案:（附上 CSV）",
            "/{p}-agent 任務:用瀏覽器打開這個網站，截圖首頁並列出所有活動日期",
            "/{p}-agent 任務:寫一個把影片轉成 GIF 的腳本，測試過再給我",
            "/{p}-agent 任務:接著上次的專案，加上深色模式",
            "/{p}-agent 任務:從頭開始做 reset:True",
        ],
    ),
    "-image": (
        "生成圖片（管理者有接上圖片服務才能用）：prompt 寫要畫什麼；model 打字篩選圖片模型，"
        "其餘選項（比例、張數、種子、不要出現的東西、描述改寫 enhance、放大、細節修補）"
        "留空就用服務的預設，模型不支援的選項會直接說不支援。"
        "prompt 用中文或英文直接描述即可，服務預設會改寫成模型習慣的寫法（wai-illustrious、anima"
        "改成 tag）。只打字時可選：wai-illustrious（動漫插畫，一張約 5 分鐘）、z-image-turbo"
        "（寫實與一般畫面，畫質最好，約 3 分鐘）、chroma1-flash（一般畫面，約 7 分鐘）、"
        "anima（動漫，約 10 分鐘）、qwen-image-2.1-turbo（一般畫面）；"
        "qwen-image-edit-2511 只能編輯，一定要附「照這個角色」的圖。"
        "附圖有兩種用途，選項分開："
        "「改這張圖」保留這張圖的構圖與姿勢、照描述重畫（例如改成雪景）；"
        "「照這個角色」保留圖中的角色，照描述畫新的場景或姿勢。"
        "要畫特定角色（動漫、遊戲、VTuber）就在 character 填角色名稱，中英文或暱稱都可以："
        "Bot 只把角色名稱交給雲端模型辨識，名稱查不到時也只用角色名稱上網搜尋，描述不會送出去；"
        "接著私下貼出角色的範例圖讓你確認"
        "（是這個角色／不是，看下一個／取消，5 分鐘沒按視同取消），確認後再決定用哪個模型："
        "有選 model 就用它；沒選就用認得這個角色的模型（wai-illustrious、anima），"
        "都不認得時找 Civitai 上這個角色的 LoRA 加在 wai-illustrious，"
        "再找不到就把範例圖當成「照這個角色」來畫；生成中的訊息會說用了哪一種。"
        "畫出來不像時，可以加上「強制lora」=True 重試：不管模型認不認得，都先找角色的 LoRA。"
        "character 不能和「照這個角色」一起用；找不到角色時改附角色圖到「照這個角色」。"
        "附「照這個角色」而沒選 model 時，改用服務另外設定的編輯模型；"
        "同時用到它不支援的選項（例如「改這張圖」「角色相似度」、negative）時仍用一般的預設模型。"
        "enhance 選生成前怎麼改寫描述：地端改寫、雲端改寫（服務判斷不適合時改用地端）或不改寫。"
        "「改這張圖」接受 PNG／JPEG／WebP，「改動幅度」0～1 越大改越多"
        "（留空用模型預設）；再附「遮罩」則只重畫遮罩白色的地方（遮罩一定要搭配「改這張圖」）。"
        "「照這個角色」的效果看模型：wai-illustrious 沿用圖中人物的"
        "長相與服裝（主要是髮色和整體感覺），不沿用構圖，「角色相似度」0～1 越大越像，"
        "可以單獨用，也可以和「改這張圖」一起用；"
        "編輯模型 qwen-image-edit-2511、qwen-image-2.1-turbo "
        "與 anima 把這張圖當成要改的圖或要保留的角色，不支援「角色相似度」，prompt 寫成指示或"
        "想要的結果（例如「把背景換成夜晚的雪林，角色、姿勢、服裝維持不變」），描述預設不改寫。"
        "qwen-image-edit-2511 最能照指示改姿勢與場景、又保留角色，"
        "一定要附「照這個角色」，一張約 10 分鐘；"
        "qwen-image-2.1-turbo 最能保留角色原樣，適合換背景，但姿勢通常不變，一張約 9 分鐘；"
        "anima（動漫風）會照指示改姿勢與場景，細節略有出入，一張約 10 分鐘。"
        "{image_queue}一次跑一個，最多 3 個在等，滿了會請你稍後再試。"
        "生成中會顯示前面還有幾個與進度，❌ 取消；圖做好會換掉「生成中」的訊息，"
        "超過 14 分鐘則另外貼在頻道。依伺服器設定，判定為成人內容的圖（或全部的圖）會以暴雷"
        "方式張貼，點開才看得到。"
        "在對話裡要明講「地端」「本機」或模型名稱（例如「用地端畫…」）才會交給這裡，圖做好會貼在"
        "頻道；沒講的話，Bot 用自己的畫圖能力，沒有就告訴你怎麼用地端。",
        [
            "/{p}-image prompt:夕陽下的貓咪，水彩風",
            "/{p}-image prompt:賽博龐克街景 aspect:16:9 count:2",
            "/{p}-image prompt:海邊的燈塔 seed:1234 negative:人物 enhance:不改寫",
            "/{p}-image prompt:改成雪景 改這張圖:（附上原圖） 改動幅度:0.5",
            "/{p}-image prompt:她坐在咖啡廳雙手捧著咖啡微笑 照這個角色:（附上角色圖）",
            "/{p}-image prompt:她在海邊散步 model:wai-illustrious 照這個角色:（附上角色圖）"
            " 角色相似度:0.8",
            "/{p}-image prompt:把背景換成夜晚的雪林，角色、姿勢、服裝維持不變"
            " model:qwen-image-2.1-turbo 照這個角色:（附上角色圖）",
            "/{p}-image prompt:在海邊散步 character:兔田佩克拉",
            "/{p}-image prompt:在海邊散步 character:兔田佩克拉 強制lora:True",
        ],
    ),
    "-export": (
        "把你在這個伺服器的個人記憶（索引、archive、每一則內容）打包成 zip 私下給你，"
        "當作自己的備份或搬家用。伺服器記憶不在裡面。",
        ["/{p}-export"],
    ),
    "-stop": (
        "取消你在這個頻道進行中的請求（例如影片太長不想等）；沒有的話，停止你的 agent 任務。"
        "回答生成中的「🤔 思考中」訊息上也有 ❌ 按鈕。",
        ["/{p}-stop"],
    ),
}

# Abilities that are not commands; shown to members and told to the model alike.
FEATURES: list[str] = [
    "**@提及** Bot 也能問，不必打指令；訊息裡的圖片會一起看，"
    "附的檔案（PDF／文字／程式碼）會讀內容。",
    "**回覆某則訊息**再 @Bot：接續那段對話，或讓 Bot 看那則訊息的文字與圖。",
    "**接得上頻道的對話**：每次提問，Bot 都會先看這個頻道最近 10 則訊息（包含其他人說的），"
    "不用先貼給它。`/{p}-reset` 之前的訊息不會自動帶入，`/{p}` 的 new:True 則完全不帶。",
    "**查更早的訊息**：Bot 需要時會自己往前翻這個頻道的紀錄，你也可以直接說"
    "「找一下上禮拜誰提到露營」「看昨天晚上大家在聊什麼」；能依時間、發言者、關鍵字找，"
    "也看得到當時貼的圖片。只查你提問的這個頻道，換模型後也能找回，限仍可讀取的訊息。",
    "**貼連結**會自動讀網頁（含 X／fixvx 貼文的全文與圖片；網站擋 Bot 時退回 Discord 預覽）。"
    "遊戲王 Neuron 的牌組分享連結（neuron.konami.net/link/…）會讀出官方資料庫上的完整牌組清單"
    "（日文卡名與張數），不必另外截圖。",
    "**連結洗參數**：貼出的連結會自動去掉 utm 等追蹤參數。Bot 會刪掉原訊息，"
    "連同文字一起重發成乾淨版並 @你；重發的訊息你不能編輯。有附件或貼圖、@ 別人、問 Bot 問題、"
    "太長、有程式碼格式等不適合重發的，或 Bot 沒有刪訊息權限時，保留原文，只在下面補上乾淨連結。"
    "伺服器主人或管理員可用 "
    "`/{p}-linkclean` 設為全部清洗、只清洗純連結或全關。"
    "Bot 代發的連結訊息下方有 🗑️ 刪除，只有原本貼連結的人能按。",
    "**預覽修正**：X、Threads、TikTok、Pixiv、Tumblr、Facebook 的貼文連結會換成 Discord 能直接"
    "播影片、看圖的版本"
    "（點進去仍回原站），確認過真的有內容才換；Pixiv R-18 與 X 敏感貼文會自動加 ||暴雷||。"
    "X 貼文混有影片或 GIF、且合計超過 10 個時，Bot 會給每一頁的連結（每頁 10 個）；"
    "全是圖片的貼文一個連結就有全部圖片。"
    "伺服器主人或管理員可用 `/{p}-embedfix` 開關，分頁在 `/{p}-linkclean` 的「x多圖分頁」設定。",
    "**貼影片連結**會看影片再回答：YouTube 直接看（長片也行），X、TikTok、Instagram、Bilibili、"
    "Reddit、Streamable 等會抓下來看；長片會先回「🎬 處理中」再改成正式答案。",
    "**模型來源**：Grok（會自己用 X 搜尋查貼文與帳號；看得到 PNG／JPEG 圖，"
    "GIF／WebP 改由 Codex 回答）、Codex、Antigravity（Gemini／Claude）{free}{local}；"
    "伺服器預設用 {default}。{free_note}",
    "**記憶**分個人與伺服器兩層，另有管理者維護的永久記憶；Bot 會在需要時自己查閱。"
    "每週還會從你最近幾段對話推測出「（推測）」開頭的個人記憶，從多位成員都提到的事整理出"
    "「（多人提及）」開頭的伺服器記憶；不對就用 `/{p}-forget` 刪掉。",
    "**會上網搜尋**：問到需要最新或可查證的事，Bot 會自己搜尋再讀網頁，不用你貼連結；"
    "答案在 X 貼文裡時（例如最近大家在玩什麼牌組），不論哪個模型回答，都會請 Grok 搜尋 X。",
    "**會寫程式算東西**：算數、資料整理、格式轉換、影片抽幀，Bot 會在隔離沙盒裡跑 Python／shell，"
    "產生的檔案直接附給你。",
    "**會查資料庫**：像英雄聯盟電競的賽程、比分、積分，Bot 會直接打官方資料 API，不靠新聞站。"
    "遊戲王卡片的繁中卡名與效果照巧巧屋卡表回答，日文、英文卡名查百鴿與 YGOPRODeck，"
    "裁定只引用 Konami 官方 Q&A 並附連結，官方沒有的問答會直接說查不到。",
    "**會定期追蹤**：YouTube／Twitch 頻道、X 帳號、露天賣場與任何網頁的新內容由隔離的 AI 判斷，"
    "符合你設定的條件才 @你；直接跟 Bot 說「追蹤 <網址>」就行，"
    "判斷紀錄用 `/{p}-track log:<編號>` 自己查，只有你看得到。",
    "**許願池**：用 `/{p}-wish` 開始許願對話，Bot 會跟你討論需求、評估技術可行性並提出替代方案，"
    "等你確認後記錄願望，開發者更新進度時會通知你。"
    "`/{p}-wishes` 列出尚未結案的願望；在許願對話中也可以請 Bot 撤回自己的願望。",
    "**回答上的按鈕**：生成中 ❌ 取消；答完後 🔁 用同一題重答（新開對話）、"
    "👍 把這段問答記進個人記憶。只有發問的人能按。",
]


# Shown only while routing is on (JEV_ENABLED).
ROUTING_FEATURE = (
    "**自動挑模型**：沒用 `/{p}-model` 指定模型的話，預設模型會依每則問題的類型與難度自動挑選"
    "（閒聊與簡單問題用輕量模型，程式與要上網查的用 Codex，X 貼文用 Grok，"
    "最難的問題大多交給 Gemini 4 Neon），"
    "回覆最下面會寫這次是哪個模型回答；同一段對話的難度只升不降，換了問題類型會改用最適合"
    "那類問題的模型，閒聊不會讓對話換模型。"
    "用 `/{p}-model` 指定模型就不會自動挑，`clear` 回到自動挑選；"
    "`/{p}` 的 effort 只改這一則的強度，對話照樣留在原本的模型。附圖片時依序用 "
    "{image} 看圖回答（前一個不能用才換下一個）；判斷不出來時，新對話用 {default}，"
    "進行中的對話維持原本的模型。許願對話（`/{p}-wish`）不自動挑，整段對話都用管理者指定的模型；"
    "用 `/{p}-model` 指定模型時用你指定的模型。"
)


# Shown only while IMAGE_GEN_URL is set (imagegen.py).
IMAGE_FEATURE = (
    "**會畫圖**：跟 Bot 說「用地端畫…」（或講本機、模型名稱），它會交給地端圖片服務生成，做好後"
    "貼在頻道；沒講地端時用 Bot 自己的畫圖能力。{image_queue}滿了會請你稍後再試。"
    "對話裡只能用文字描述；要附圖（改這張圖、照這個角色）、指定角色名稱、模型、比例、張數等選項"
    "請用 `/{p}-image`。"
)


# Shown only while CARDSCAN_URL is set (cardscan.py).
CARD_FEATURE = (
    "**認得遊戲王卡**：貼 Neuron 牌組截圖、攤在桌上的卡片照片或單張卡，問 Bot 這是什麼牌，"
    "它會依卡圖認出每張卡、合併張數，並分主牌組、額外牌組（截圖還分得出副牌組）。"
    "依卡圖比對，異圖與日版、美版卡圖不同的卡可能認錯，不確定的會標出來。"
)


# Shown only while EMOJI_ENABLED is on (emoji.py).
EMOJI_FEATURE = (
    "**看得懂伺服器表情**：訊息裡（含你回覆的那則）的本伺服器自訂表情，Bot 會照大家平常的用法"
    "理解意思；說明每天依 Bot 看得到的頻道裡的使用情形與表情圖片整理，"
    "用得少的只描述長相，動態表情只看名字。"
)
# With EMOJI_REPLY on as well (emoji.py `reply`).
EMOJI_REPLY_FEATURE = (
    "**回覆會用伺服器表情**：Bot 回答時偶爾會用本伺服器的靜態自訂表情，"
    "只用意思清楚的，程式碼和連結裡不會換成表情。"
)


# In the model-source line while LOCAL_LLM_URL is set.
LOCAL_SOURCE = (
    "、伺服器自己跑的地端模型（和畫圖共用一張顯卡，要排隊時會顯示前面還有幾個，隊伍滿了請稍後再試）"
)


def _features(
    image_order: str,
    emoji: bool = False,
    emoji_reply: bool = False,
    image: bool = False,
    cards: bool = False,
    sources: Collection[str] = (),
) -> list[str]:
    """The ability list; with routing on (`image_order` names the image list, from
    config/routing.json) it also explains automatic model choice, with emoji on how the
    server's own emoji are read, with `emoji_reply` too that answers use them, and with the
    image service (`image`) that the Bot draws, with the card service (`cards`) that it
    recognises Yu-Gi-Oh cards in images. `sources`: see _fill_sources."""
    features = list(FEATURES)
    if image_order:
        features.append(ROUTING_FEATURE.replace("{image}", image_order))
    if image:
        features.append(IMAGE_FEATURE)
    if cards:
        features.append(CARD_FEATURE)
    if emoji:
        features.append(EMOJI_FEATURE)
        if emoji_reply:
            features.append(EMOJI_REPLY_FEATURE)
    return [_fill_sources(f, sources) for f in features]


def _fill_sources(text: str, sources: Collection[str]) -> str:
    """Fill in what depends on the model sources /model offers here (`sources`, backend names
    in menu order), so that a router that is switched off is not described."""
    free = [ROUTER_LABELS[router] for router in (OPENROUTER, ORCAROUTER) if router in sources]
    local = LOCAL in sources
    parts = {
        "{providers}": "／".join(BACKEND_LABELS[source] for source in sources),
        "{free_menu}": f"；{'、'.join(free)} 只列免費模型" if free else "",
        "{free}": f"、{' 與 '.join(free)} 的免費模型" if free else "",
        "{free_note}": "免費模型可能不穩或下架，回錯就換一個。" if free else "",
        "{local}": LOCAL_SOURCE if local else "",
        "{image_queue}": "地端模型和圖片共用一張顯卡、一條隊伍，" if local else "圖片要排隊，",
    }
    for placeholder, part in parts.items():
        text = text.replace(placeholder, part)
    return text


def _names_missing_source(example: str, sources: Collection[str]) -> bool:
    return any(
        f"provider:{label}" in example
        for router, label in ROUTER_LABELS.items()
        if router not in sources
    )


def _fill(text: str, prefix: str, default: str) -> str:
    return text.replace("{p}", prefix).replace("{default}", default)


def render_guide(
    prefix: str,
    registered: Iterable[str],
    default: str = "Codex",
    image_order: str = "",
    emoji: bool = False,
    emoji_reply: bool = False,
    image: bool = False,
    cards: bool = False,
    sources: Collection[str] = (),
) -> str:
    """The member-facing guide for /<prefix>-help, in registered-command order. `default`
    is DEFAULT_MODEL as members read it and `sources` the backends /model offers; both are
    configuration, so never written in the text."""
    p = prefix
    blocks = [f"**/{p} 指令說明**"]
    for name in registered:
        suffix = name.removeprefix(prefix)
        summary, examples = COMMAND_GUIDE[suffix]
        lines = [f"**/{name}**", _fill_sources(_fill(summary, p, default), sources)]
        lines += [
            f"　`{_fill(example, p, default)}`"
            for example in examples
            if not _names_missing_source(example, sources)
        ]
        blocks.append("\n".join(lines))
    blocks.append(
        "**不用指令也能做的事**\n"
        + "\n".join(
            f"・{_fill(f, p, default)}"
            for f in _features(image_order, emoji, emoji_reply, image, cards, sources)
        )
    )
    return "\n\n".join(blocks)


def render_sheet(
    prefix: str,
    commands: Iterable[tuple[str, str, list[str]]],
    default: str = "Codex",
    image_order: str = "",
    emoji: bool = False,
    emoji_reply: bool = False,
    image: bool = False,
    cards: bool = False,
    sources: Collection[str] = (),
) -> str:
    """The compact sheet injected into the model's prompt: one line per command plus the
    feature list, Markdown stripped so it reads as facts rather than formatting."""
    lines = [f"這個 Bot 的斜線指令（前綴 /{prefix}）："]
    for name, description, params in commands:
        suffix = f"（參數：{'、'.join(params)}）" if params else ""
        lines.append(f"/{name} — {description}{suffix}")
    lines.append(
        "其他用法："
        + " ".join(
            _fill(f, prefix, default).replace("**", "")
            for f in _features(image_order, emoji, emoji_reply, image, cards, sources)
        )
    )
    return "\n".join(lines)
