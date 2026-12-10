# Banu Mart order bot (Tamil / English)

## Run
pip install -r requirements.txt
export $(cat .env | xargs)      # copy .env.example to .env and fill it
uvicorn main:app --port 8000
ngrok http 8000                 # put the https URL in BASE_URL

## Twilio console
- Virtual number > Voice webhook (POST):  BASE_URL/voice/incoming
- WhatsApp sender > incoming message webhook (POST): BASE_URL/whatsapp/incoming

## Test
1. Call the number, press 1 (Tamil) or 2 (English), say: "அரிசி 1 கிலோ, Gold Winner 1 litre 2".
2. Confirm -> order arrives on the owner's WhatsApp.
3. Owner replies: "1 gold winner illa, sugar available" -> bot calls the customer back.
