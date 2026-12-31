#!/usr/bin/env bash
# Створює безкоштовну машину для бота в Google Cloud. Запускати один раз після `gcloud auth login`.
# Усе в межах Free Tier: e2-micro в us-central1, диск pd-standard, жодної зовнішньої IPv4 (вона платна).
set -euo pipefail

REGION=us-central1
ZONE=us-central1-a
NAME=meawbot

gcloud services enable compute.googleapis.com iap.googleapis.com
gcloud compute networks create $NAME --subnet-mode=custom
gcloud compute networks subnets create $NAME --network=$NAME --region=$REGION --range=10.10.0.0/24 \
  --stack-type=IPV4_IPV6 --ipv6-access-type=EXTERNAL
# SSH лише через Google (IAP), з інтернету порт закритий.
gcloud compute firewall-rules create $NAME-iap --network=$NAME --direction=INGRESS \
  --allow=tcp:22 --source-ranges=35.235.240.0/20
gcloud compute instances create $NAME --zone=$ZONE --machine-type=e2-micro \
  --image-family=debian-13 --image-project=debian-cloud \
  --boot-disk-size=10GB --boot-disk-type=pd-standard \
  --network-interface=subnet=$NAME,stack-type=IPV4_IPV6,ipv6-network-tier=PREMIUM,no-address \
  --no-service-account --no-scopes

echo "Перевірка: зовнішньої IPv4 має не бути, тип диска pd-standard."
gcloud compute instances describe $NAME --zone=$ZONE \
  --format="yaml(machineType,networkInterfaces[].accessConfigs,networkInterfaces[].ipv6AccessConfigs)"
gcloud compute disks describe $NAME --zone=$ZONE --format="value(type,sizeGb)"
echo "Чи доступний Telegram через IPv6 (очікується код 302):"
gcloud compute ssh $NAME --zone=$ZONE --tunnel-through-iap \
  --command="curl -6 -s -m 15 -o /dev/null -w '%{http_code}\n' https://api.telegram.org/"
