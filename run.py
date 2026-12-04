import multiprocessing

from copydeck.main import main

if __name__ == "__main__":
    multiprocessing.freeze_support()
    main()
