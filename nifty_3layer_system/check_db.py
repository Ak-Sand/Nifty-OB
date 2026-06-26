import sqlite3
import pandas as pd

db = "data/trading_metrics.db"
conn = sqlite3.connect(db)

print("--- 1a. option_positions: trade_mode & status ---")
df1a = pd.read_sql_query("SELECT trade_mode, status, COUNT(*) as count FROM option_positions GROUP BY trade_mode, status", conn)
print(df1a.to_string(index=False))

print("\n--- 1b. option_positions: trade_mode & outcome (CLOSED) ---")
df1b = pd.read_sql_query("SELECT trade_mode, outcome, COUNT(*) as count FROM option_positions WHERE status = 'CLOSED' GROUP BY trade_mode, outcome", conn)
print(df1b.to_string(index=False))

print("\n--- 2. live_trade_journal: transaction_type & order_status ---")
df2 = pd.read_sql_query("SELECT transaction_type, order_status, COUNT(*) as count FROM live_trade_journal GROUP BY transaction_type, order_status", conn)
print(df2.to_string(index=False))

print("\n--- 3. Latest 10 live positions ---")
df3 = pd.read_sql_query("SELECT id, symbol, option_type, strike, status, entry_time, exit_time, pnl, outcome, lot_size, num_lots FROM option_positions WHERE trade_mode='live' ORDER BY id DESC LIMIT 10", conn)
print(df3.to_string(index=False))

print("\n--- 4. Latest 10 journal entries ---")
df4 = pd.read_sql_query("SELECT id, symbol, option_type, strike, transaction_type, quantity, lot_size_per_lot, order_status, avg_traded_price, updated_at, message FROM live_trade_journal ORDER BY id DESC LIMIT 10", conn)
print(df4.to_string(index=False))

conn.close()
