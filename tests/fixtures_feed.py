from datetime import datetime, timezone

NOW = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)

FEED = b"""<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel><title>x</title>
<item><title>Duolingo sued by investors - Yahoo Finance</title>
<link>https://news.google.com/rss/articles/AAA?oc=5</link><guid isPermaLink="false">AAA</guid>
<pubDate>Fri, 04 Dec 2026 13:33:13 GMT</pubDate>
<description>&lt;a href="x"&gt;Duolingo sued&lt;/a&gt;</description>
<source url="https://finance.yahoo.com">Yahoo Finance</source></item>
<item><title>Old story - Example News</title><link>https://news.google.com/rss/articles/BBB?oc=5</link>
<guid isPermaLink="false">BBB</guid><pubDate>Mon, 01 Jan 2026 00:00:00 GMT</pubDate>
<source url="https://www.example.com">Example News</source></item>
<item><title>Future dated - Example News</title><link>https://news.google.com/rss/articles/CCC?oc=5</link>
<guid isPermaLink="false">CCC</guid><pubDate>Fri, 01 Jan 2027 00:00:00 GMT</pubDate>
<source url="https://www.example.com">Example News</source></item>
</channel></rss>"""
