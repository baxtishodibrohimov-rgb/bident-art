#!/usr/bin/env bash
# Server holatini ko'rish (faqat o'qiydi, hech narsani o'zgartirmaydi).
# Ishga tushirish: sudo bash tekshir.sh
s(){ echo; echo "===== $1 ====="; }
s "Tizim";      hostnamectl 2>/dev/null || uname -a; cat /etc/os-release | head -3; uptime
s "IP";         curl -4 -s --max-time 5 ifconfig.me; echo; ip -4 -br addr
s "Resurslar";  nproc; free -h; df -h / /var /opt 2>/dev/null
s "Ochiq portlar"; ss -tulpn
s "Ishlayotgan xizmatlar"; systemctl list-units --type=service --state=running --no-pager --no-legend | awk '{print $1}'
s "Docker";     command -v docker >/dev/null && docker ps -a --format '{{.Names}}\t{{.Image}}\t{{.Status}}\t{{.Ports}}' || echo "docker yo'q"
s "Python";     python3 --version 2>&1; ls /usr/bin/python3* 2>/dev/null | tr '\n' ' '; echo
s "Nginx";      command -v nginx >/dev/null && { nginx -v 2>&1; ls /etc/nginx/sites-enabled/; grep -rh "server_name\|proxy_pass\|listen" /etc/nginx/sites-enabled/ 2>/dev/null | sort -u; } || echo "nginx yo'q"
s "Apache/Caddy"; for x in apache2 caddy traefik; do command -v $x >/dev/null && echo "$x bor"; done
s "Sertifikatlar"; ls /etc/letsencrypt/live 2>/dev/null || echo "letsencrypt yo'q"
s "Firewall";   ufw status 2>/dev/null || echo "ufw yo'q"; iptables -S INPUT 2>/dev/null | head
s "/opt va /srv"; ls -la /opt /srv /var/www 2>/dev/null
s "Foydalanuvchilar"; awk -F: '$3>=1000 && $3<65000 {print $1, $6, $7}' /etc/passwd
s "Cron";       ls /etc/cron.d; crontab -l 2>/dev/null
s "Bizning dastur"; systemctl status cliniccards-hisobot --no-pager 2>&1 | head -5
