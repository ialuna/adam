from gpiozero import Button
from signal import pause
from datetime import datetime

PIN = 13  # GPIO13 (pin físico 33)

sensor = Button(PIN, pull_up=True, bounce_time=0.01)

contador = 0

def detectar_pulso():
    global contador
    contador += 1
    print(f"Pulso detectado #{contador} - {datetime.now()}")

sensor.when_pressed = detectar_pulso

print("Esperando pulsos en GPIO13...")

pause()