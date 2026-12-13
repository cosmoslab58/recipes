"""Submit every URL in the live sitemap to IndexNow (Bing, Yandex, Seznam...). Google ignores IndexNow."""
import json
import re
import sys
import urllib.request

key = sys.argv[1]
base = "https://recipes.cosmoslab.dev"
sm = urllib.request.urlopen(f"{base}/sitemap.xml", timeout=20).read().decode()
urls = re.findall(r"<loc>(.*?)</loc>", sm)
body = json.dumps({"host": "recipes.cosmoslab.dev", "key": key, "keyLocation": f"{base}/{key}.txt", "urlList": urls}).encode()
req = urllib.request.Request("https://api.indexnow.org/indexnow", data=body, headers={"Content-Type": "application/json; charset=utf-8"})
with urllib.request.urlopen(req, timeout=20) as r:
    print(r.status, len(urls), "urls")
