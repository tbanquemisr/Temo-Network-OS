# Temo 13.10 — النسخة النهائية الجاهزة للتثبيت النظيف والترقية الآمنة (`1.0.0-lab.vpn13.10-stable`)

## إيه الجديد في Temo 13.10؟
1. **نظام مجموعات المستخدمين الهرمي الموحّد (`User Groups`):**
   - هيكلة كاملة (`Line -> Group -> Person -> Device`) لإدارة سرعات وحصص المجموعات (يومي + شهري + ذكي + أوقات الذروة) بدون أي تعديل في قاعدة البيانات SQLite (متوافق 100% مع الرجوع لـ 13.8).
2. **تقليل هادر التحميل وقت الذروة بدون التأثير على الاستقرار:**
   - على الخطوط الأقل من `15 Mbps`: تفعيل **eBPF `rwnd` لكل IP ومجموعة** مع تثبيت `SYN MSS <= 1000 B` وحد نافذة آمن `2000 B` (`2× MSS` بدون أي خطر Delayed-ACK) + `SYN` Window Clamping + `CAKE rtt 300ms` + `fq_codel` منخفض السرعة (مُختبر فعليًا على الذروة عند `6.4 Mbps`: تقليل الدروب ~30% وتقليل `av_delay` و `sp_delay` للنص).
   - على الخطوط `15 Mbps` فأعلى: يعمل تلقائيًا بـ `MSS 1460 B` وحد `2920 B` و CAKE الافتراضي.
3. **إصلاحات التثبيت النظيف الشاملة:**
   - تثبيت تلقائي لـ `clang` و `linux-tools-common` و `bpftool` في `installer.sh`.
   - دعم Multi-LAN آمن عبر `bpftool` map IDs، وتنظيف كامل في `_teardown()`، ومسح `/run/temo-rwnd` في `Temo-Uninstall.py`.
   - ترقية مباشرة وآمنة من 33 إصدار سابق (بما فيها `Temo 13.8`).

## خطوات الترقية الآمنة عن بُعد (Remote-Safe على NUC)
```bash
cd ~/Downloads
unzip -o Temo13.10-All-in-One-Full.zip -d Temo13.10-All-in-One-Full
cd Temo13.10-All-in-One-Full/Temo-All-in-One

sudo nft -f - <<'EOF'
table inet temo_upg_quiet {
  chain input  { type filter hook input  priority -350; policy accept; iifname "enp2s0" drop; }
  chain output { type filter hook output priority -350; policy accept; oifname "enp2s0" drop; }
}
EOF
(sleep 180; sudo nft delete table inet temo_upg_quiet 2>/dev/null) &
bash Temo-Quick-Setup.sh
sudo nft delete table inet temo_upg_quiet 2>/dev/null || true
```

اختر **`1`** (Accept local LAB build) ثم **`1`** (Upgrade).
