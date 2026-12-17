# Hosting TravelGo on AWS EC2 (From Scratch)

This guide walks through setting up every AWS service needed for TravelGo in region `ap-southeast-2` (Sydney) and deploying the Flask app with Gunicorn, `systemd`, and Nginx.

---

## 1. Create DynamoDB Tables

Open **AWS Console → DynamoDB** (make sure the top-right region is **Asia Pacific (Sydney) `ap-southeast-2`**) and create two tables:

### Table 1: `travel-users`
- **Table name:** `travel-users`
- **Partition key:** `email` (`String`)
- Leave **Sort key** empty.
- **Table settings:** Default settings (On-demand capacity is simplest for starting out).

### Table 2: `bookings`
- **Table name:** `bookings`
- **Partition key:** `booking_id` (`String`)
- Leave **Sort key** empty.
- **Table settings:** Customize settings → **Secondary indexes → Create global index**:
  - **Index name:** `email-index`
  - **Partition key:** `email` (`String`)
  - **Attribute projections:** `All`
- Create the table and wait until both tables show status **Active**.

---

## 2. Create an SNS Topic (Optional Email Notifications)

If you want booking confirmation emails sent via Amazon SNS:

1. Open **AWS Console → Simple Notification Service (SNS)** in `ap-southeast-2`.
2. Go to **Topics → Create topic**:
   - **Type:** `Standard`
   - **Name:** `travelgo-notifications`
3. Copy the resulting **Topic ARN** (looks like `arn:aws:sns:ap-southeast-2:<ACCOUNT_ID>:travelgo-notifications`).
4. Inside the topic, click **Create subscription**:
   - **Protocol:** `Email`
   - **Endpoint:** your email address
5. Open your inbox and click **Confirm subscription**.

---

## 3. Create an IAM Role for EC2

Instead of putting AWS access keys on your server, attach an IAM Role to the EC2 instance:

1. Open **AWS Console → IAM → Roles → Create role**.
2. **Trusted entity type:** `AWS service` → **Use case:** `EC2` → Next.
3. Skip adding broad managed policies for now, click Next, name the role `TravelGoEC2Role`, and create it.
4. Open `TravelGoEC2Role` → **Permissions → Add permissions → Create inline policy → JSON** and paste (replace `<ACCOUNT_ID>` with your 12-digit AWS account ID):

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": [
        "dynamodb:GetItem",
        "dynamodb:PutItem",
        "dynamodb:UpdateItem",
        "dynamodb:DeleteItem",
        "dynamodb:Query",
        "dynamodb:Scan"
      ],
      "Resource": [
        "arn:aws:dynamodb:ap-southeast-2:<ACCOUNT_ID>:table/travel-users",
        "arn:aws:dynamodb:ap-southeast-2:<ACCOUNT_ID>:table/bookings",
        "arn:aws:dynamodb:ap-southeast-2:<ACCOUNT_ID>:table/bookings/index/email-index"
      ]
    },
    {
      "Effect": "Allow",
      "Action": "sns:Publish",
      "Resource": "arn:aws:sns:ap-southeast-2:<ACCOUNT_ID>:travelgo-notifications"
    }
  ]
}
```

5. Name the policy `TravelGoAppPolicy` and save it.

---

## 4. Launch an EC2 Instance

1. Open **AWS Console → EC2 → Launch instance** (in `ap-southeast-2`).
2. **Name:** `travelgo-server`
3. **AMI:** **Ubuntu Server 24.04 LTS** (or 22.04 LTS)
4. **Instance type:** `t2.micro` or `t3.micro`
5. **Key pair:** Create a new `.pem` key pair and download it safely.
6. **Network settings (Security Group):**
   - Allow **SSH (`22`)** from **My IP**
   - Allow **HTTP (`80`)** from **Anywhere (`0.0.0.0/0`)**
7. **Advanced details → IAM instance profile:** Select `TravelGoEC2Role`.
8. Click **Launch instance** and note its **Public IPv4 address**.

---

## 5. Upload the Project & Install Dependencies

From your Windows PowerShell terminal in `D:\aws-projects`:

```powershell
# Upload project folder to Ubuntu EC2 (replace path to .pem and IP)
scp -i "C:\path\to\your-key.pem" -r D:\aws-projects\sample-project-2 ubuntu@<EC2_PUBLIC_IP>:/home/ubuntu/sample-project-2
```

Then SSH into your EC2 instance:

```bash
ssh -i "C:\path\to\your-key.pem" ubuntu@<EC2_PUBLIC_IP>
```

On the EC2 instance, install system packages and Python dependencies:

```bash
sudo apt update
sudo apt install -y python3-venv python3-pip nginx

cd /home/ubuntu/sample-project-2
python3 -m venv venv
source venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt
```

Create your `.env` file on the EC2 server:

```bash
python3 -c "import secrets; print('FLASK_SECRET_KEY=' + secrets.token_hex(32))"
cat <<'EOF' > .env
FLASK_SECRET_KEY=<paste-generated-key-here>
AWS_REGION=ap-southeast-2
USERS_TABLE=travel-users
BOOKINGS_TABLE=bookings
SNS_TOPIC_ARN=
EOF
nano .env
```

In `.env`, paste the generated `FLASK_SECRET_KEY`, keep `AWS_REGION=ap-southeast-2`, and set `SNS_TOPIC_ARN` to your topic ARN (or leave it empty to skip SNS).

---

## 6. Run Permanently with `systemd` + `nginx`

Create a systemd service so TravelGo starts automatically on boot:

```bash
sudo tee /etc/systemd/system/travelgo.service > /dev/null <<'EOF'
[Unit]
Description=TravelGo Gunicorn Application
After=network.target

[Service]
User=ubuntu
Group=www-data
WorkingDirectory=/home/ubuntu/sample-project-2
EnvironmentFile=/home/ubuntu/sample-project-2/.env
Environment="GUNICORN_BIND=127.0.0.1:5000"
ExecStart=/home/ubuntu/sample-project-2/venv/bin/gunicorn -c /home/ubuntu/sample-project-2/gunicorn.conf.py app:app
Restart=always

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable --now travelgo
sudo systemctl status travelgo
```

Configure Nginx to serve the app on port `80`:

```bash
sudo tee /etc/nginx/sites-available/travelgo > /dev/null <<'EOF'
server {
    listen 80;
    server_name _;

    location / {
        proxy_pass http://127.0.0.1:5000;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
EOF

sudo ln -sf /etc/nginx/sites-available/travelgo /etc/nginx/sites-enabled/travelgo
sudo rm -f /etc/nginx/sites-enabled/default
sudo nginx -t
sudo systemctl restart nginx
```

---

## 7. Verify

Open in your browser:
- `http://<EC2_PUBLIC_IP>/health` → should return `{"status": "ok"}`
- `http://<EC2_PUBLIC_IP>/` → TravelGo home page

Useful debugging commands on EC2:
```bash
sudo journalctl -u travelgo -f
```
