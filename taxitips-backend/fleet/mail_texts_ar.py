"""
Den arabiska delen av provmejlen och värvningsmejlet (fleet/notifications.py).

Egen fil för att någon som läser arabiska ska kunna granska allt på ett ställe
utan att läsa Python runt omkring. Samma regler som den svenska texten: få ord,
korta meningar, inga facktermer. Orden följer appens arabiska översättning
(taxitips-app/lib/l10n/app_ar.arb): "الفترة التجريبية" = provet,
"مقاطعة" = län, "تنبيه" = tips.

Mejlet är svenska först, sedan en avskiljare, sedan den här texten.
Platshållarna ({...}) fylls i av notifications.py; länkar och koder står på
egna rader så att de inte hamnar mitt i en mening som läses från höger.
"""

from __future__ import annotations

GREETING = "مرحباً!"
QUESTIONS = "أسئلة؟ رُدّ على هذه الرسالة."

MONTHS = (
    "يناير", "فبراير", "مارس", "أبريل", "مايو", "يونيو",
    "يوليو", "أغسطس", "سبتمبر", "أكتوبر", "نوفمبر", "ديسمبر",
)


def date(when) -> str:
    """"2 يناير": dag och månad, som den svenska texten."""
    return f"{when.day} {MONTHS[when.month - 1]}"


def referral(code: str, link: str) -> str:
    return (
        "أخبر زميلاً عن Taxi Tips.\n"
        f"رمزك هو: {code}\n"
        "عندما يبدأ زميلك، تحصلان كلاكما على شهر مجاني.\n"
        f"{link}"
    )


def trial_started(*, until: str, link: str, referral_text: str) -> str:
    free = f"وهي مجانية حتى {until}." if until else "وهي مجانية لمدة 30 يوماً."
    return (
        f"{GREETING}\n\n"
        f"بدأت الفترة التجريبية. {free}\n\n"
        "كيف تبدأ:\n"
        "1. افتح التطبيق.\n"
        "2. اختر مقاطعتك.\n"
        "3. قُد سيارتك. التطبيق يخبرك عندما يحتاج الناس إلى تاكسي.\n\n"
        "هل تريد الاستمرار بعد التجربة؟ هنا ترى السعر:\n"
        f"{link}\n\n"
        + (f"{referral_text}\n\n" if referral_text else "")
        + QUESTIONS
    )


def trial_nudge_missed(*, county: str) -> str:
    return (
        f"{GREETING}\n\n"
        f"فاتتك تنبيهات في {county} خلال آخر 24 ساعة. القائمة في الأعلى.\n\n"
        "افتح التطبيق لترى التنبيه القادم.\n\n"
        f"{QUESTIONS}"
    )


def trial_week(*, county: str, shown: int, sent: int, referral_text: str) -> str:
    if county:
        numbers = (
            f"عدد التنبيهات في {county} هذا الأسبوع: {shown}.\n"
            f"عدد الإشعارات التي أرسلها التطبيق: {sent}."
        )
    else:
        numbers = "اختر مقاطعتك في التطبيق لتصلك التنبيهات."
    return (
        f"{GREETING}\n\n"
        "انتهى أسبوعك الأول.\n\n"
        f"{numbers}\n\n"
        + (f"{referral_text}\n\n" if referral_text else "")
        + QUESTIONS
    )


def trial_check_in(*, phone: str) -> str:
    contact = f"رُدّ على هذه الرسالة أو اتصل بنا:\n{phone}" if phone else "رُدّ على هذه الرسالة."
    return (
        f"{GREETING}\n\n"
        "هل يعمل التطبيق جيداً معك؟\n\n"
        f"{contact}\n"
        "يسعدنا أن نساعدك."
    )


def trial_winback(*, link: str) -> str:
    return (
        f"{GREETING}\n\n"
        "انتهت الفترة التجريبية قبل أسبوع.\n\n"
        "هل تريد التنبيهات مرة أخرى؟ هنا ترى السعر ويمكنك البدء:\n"
        f"{link}\n\n"
        "الرابط صالح لمدة 30 يوماً.\n\n"
        f"{QUESTIONS}"
    )


def referral_rewarded(*, until: str) -> str:
    line = f"حصلت على شهر مجاني. التطبيق مجاني لك حتى {until}." if until else "حصلت على شهر مجاني."
    return (
        f"{GREETING}\n\n"
        "انضم زميلك إلى Taxi Tips.\n"
        f"{line}\n\n"
        "شكراً لك!"
    )
