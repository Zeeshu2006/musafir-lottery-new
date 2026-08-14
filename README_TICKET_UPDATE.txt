WHAT CHANGED
=============
1) ticket_maker.py now uses a real ticket blueprint image.
2) Edit ONLY this line in ticket_maker.py before starting a new lottery:
   DEFAULT_TICKET_BLUEPRINT = "your_ticket_image.png"
3) Put that image file in the SAME folder as bot.py and ticket_maker.py.
4) When you run ,start, the currently set blueprint file is saved for that lottery.
5) So each lottery can keep its own ticket image, even if you change the line later for the next lottery.

FILES TO REPLACE
================
- bot.py
- db.py
- ticket_maker.py
- security.py
- requirements.txt

IMPORTANT
=========
If your current ticket image already has the word PARTICIPANT printed in the golden box,
then the username will be drawn on top of that area. Best result is when that box is blank
or lightly styled so the username is clearly visible.
