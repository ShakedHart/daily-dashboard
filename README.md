# מרכז הבקרה היומי — GitHub Pages + Actions (100% בענן)

מסך אחד מאוחד לשוק ההון (כולל CNN Fear & Greed ו-ANET), ספורט ותקצירי יוטיוב (10 קבוצות) ומוזיקה (אדל, לנה דל ריי, בילי אייליש) — בלי להריץ שום קובץ על המחשב שלך.

## הקמה מלאה דרך הדפדפן (5 דקות, ללא Git וללא התקנות)

1. פתח ריפוזיטורי **ציבורי (Public)** חדש ב-GitHub (למשל `daily-dashboard`) וסמן **Add a README file**.
   *(בחשבון GitHub Free, שירות GitHub Pages חינמי לריפוזיטורים ציבוריים).*
2. הפעל את GitHub Pages **לפני** הרצת ה-Workflow:
   - כנס ל-**Settings → Pages**.
   - תחת **Build and deployment → Source**, בחר **GitHub Actions**.
3. העלה את הקבצים מהתיקייה שחילצת:
   - לחץ **Add file → Upload files** וגרור פנימה את `index.html`, `requirements.txt`, תיקיית `scripts` ותיקיית `.github`, ולחץ **Commit changes**.
   - **שים לב:** אם Windows הסתיר את תיקיית `.github` והיא לא עלתה, לחץ **Add file → Create new file**, הקלד בשם הקובץ `.github/workflows/dashboard.yml`, הדבק את התוכן של `dashboard.yml` ושמור.
4. *(אופציונלי — מומלץ למחירי מניות ארה"ב בזמן אמת)*:
   - הוצא מפתח חינמי ב-[Finnhub](https://finnhub.io/register).
   - ב-GitHub כנס ל-**Settings → Secrets and variables → Actions → New repository secret**.
   - שם: `FINNHUB_API_KEY`, ערך: המפתח שלך (מוצפן ונסתר גם בריפו ציבורי).
5. כנס ללשונית **Actions**, בחר ב-**עדכון ופריסת הדשבורד היומי** ולחץ **Run workflow**.
6. תוך ~דקה האתר שלך יהיה זמין בכתובת `https://<שם-המשתמש-שלך>.github.io/<שם-הריפו>/` (גם מהמחשב וגם מהאייפון), ויתעדכן אוטומטית 5 פעמים ביום.
