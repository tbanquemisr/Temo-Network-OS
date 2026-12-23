# Temo 13.8 — النسخة الجاهزة بالكامل للأجهزة الجديدة والترقية الآمنة (`1.0.0-lab.vpn13.8-stable`)

## إيه الجديد في Temo 13.8؟
1. **إصلاح شهادة HTTPS المولّدة من الداشبورد (`api/app.py` — `enforce_https`):**
   - عند تفعيل **Enforce HTTPS** من الواجهة على أي جهاز جديد، الشهادة أصبحت تتولّد تلقائيًا بـ `subjectAltName` (SAN) يشمل IP الـ LAN الفعلي للجهاز (و`127.0.0.1` + `temo-gateway` + `quota-gateway` + `localhost`)، وبالتالي أي ترقية مستقبلية بـ `Temo-Update.py` تعدّي فحص الصحة من غير خطأ `curl: (60)`.
2. **يحتوي على كل إصلاحات Temo 13.7** (الحماية المزدوجة لعودة `net.ipv4.ip_forward = 1` تلقائيًا بعد الريستارت أو انقطاع الكهرباء في `network_transaction.py` و`run.py`).
3. **يحتوي على كل تحسينات Temo 13.6** (تقليل هدر التحميل إلى ~3.2% و`av_delay ~3.3ms` عبر eBPF `rwnd` + CAKE `ingress` + `udp dport 443 reject`).
4. **ترقية مباشرة وآمنة من Temo 13.7 / 13.6** (وأي إصدار سابق مدعوم) أو تثبيت نظيف على أي جهاز جديد بدون أي تدخل يدوي.

## خطوات الترقية الآمنة عن بُعد (Remote-Safe على NUC)
```bash
cd ~/Downloads
unzip -o Temo13.8-All-in-One-Full.zip -d Temo13.8-All-in-One-Full
cd Temo13.8-All-in-One-Full/Temo-All-in-One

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
