from gpiozero import LED
from time import sleep

laser = LED(17)

while True:
    laser.on()
    print("Laser on")
    sleep(2)
    laser.off()
    print ("Laser off")
    sleep(2)
