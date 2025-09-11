indices = [1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,16,17,18,19,20,21,22,23,24,25,26,27,28,29,30]
sim_procs = 2
lookback = 3
candles = [1,2,3,4,5,6,7,8,9,10,11,12,13,14,15,16,17,18,19,20,21,22,23,24,25,26,27,28,29,30]

chunk = len(indices) // max(1, sim_procs)
ranges = [(s, min(s + chunk, len(candles))) for s in range(lookback, len(candles), chunk)]

print(chunk)
print(ranges)