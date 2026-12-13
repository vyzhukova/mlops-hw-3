import app
if app.DB.exists(): app.DB.unlink()
print('Removed only the project SQLite database. Seed data is preserved.')
