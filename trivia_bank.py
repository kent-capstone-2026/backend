"""The trivia question bank. Each day's rounds draw questions from here (see trivia.py).

Ids must stay stable once a question has been played: rounds store the ids they used. To retire
a question, delete it; rounds that used it simply skip it. `answer` is the index of the correct
option. Add topics freely; every topic needs at least QUESTIONS_PER_ROUND questions.
"""

TOPICS = {
    "opening-lines": "Opening lines",
    "pen-names": "Pen names",
    "fantasy": "Fantasy & dragons",
    "classics": "Classics & their authors",
}

QUESTIONS = [
    # --- Opening lines ------------------------------------------------------------
    {"id": "ol-1", "topic": "opening-lines", "question": "“It is a truth universally acknowledged, that a single man in possession of a good fortune, must be in want of a wife.”", "options": ["Emma", "Pride and Prejudice", "Persuasion", "Sense and Sensibility"], "answer": 1},
    {"id": "ol-2", "topic": "opening-lines", "question": "“Call me Ishmael.”", "options": ["Treasure Island", "The Old Man and the Sea", "Moby-Dick", "Robinson Crusoe"], "answer": 2},
    {"id": "ol-3", "topic": "opening-lines", "question": "“Last night I dreamt I went to Manderley again.”", "options": ["Jane Eyre", "Rebecca", "Wuthering Heights", "The Woman in White"], "answer": 1},
    {"id": "ol-4", "topic": "opening-lines", "question": "“It was a bright cold day in April, and the clocks were striking thirteen.”", "options": ["Brave New World", "Fahrenheit 451", "We", "Nineteen Eighty-Four"], "answer": 3},
    {"id": "ol-5", "topic": "opening-lines", "question": "“In a hole in the ground there lived a hobbit.”", "options": ["The Hobbit", "The Fellowship of the Ring", "The Silmarillion", "Watership Down"], "answer": 0},
    {"id": "ol-6", "topic": "opening-lines", "question": "“Happy families are all alike; every unhappy family is unhappy in its own way.”", "options": ["War and Peace", "Crime and Punishment", "Anna Karenina", "The Brothers Karamazov"], "answer": 2},
    {"id": "ol-7", "topic": "opening-lines", "question": "“It was the best of times, it was the worst of times…”", "options": ["Great Expectations", "A Tale of Two Cities", "Bleak House", "Oliver Twist"], "answer": 1},
    {"id": "ol-8", "topic": "opening-lines", "question": "“Mrs Dalloway said she would buy the flowers herself.”", "options": ["To the Lighthouse", "Howards End", "Mrs Dalloway", "Orlando"], "answer": 2},
    {"id": "ol-9", "topic": "opening-lines", "question": "“Many years later, as he faced the firing squad, Colonel Aureliano Buendía was to remember that distant afternoon when his father took him to discover ice.”", "options": ["Love in the Time of Cholera", "The House of the Spirits", "Pedro Páramo", "One Hundred Years of Solitude"], "answer": 3},
    {"id": "ol-10", "topic": "opening-lines", "question": "“The sky above the port was the color of television, tuned to a dead channel.”", "options": ["Neuromancer", "Snow Crash", "Do Androids Dream of Electric Sheep?", "Dune"], "answer": 0},
    {"id": "ol-11", "topic": "opening-lines", "question": "“It was a pleasure to burn.”", "options": ["Nineteen Eighty-Four", "The Handmaid's Tale", "Fahrenheit 451", "Lord of the Flies"], "answer": 2},
    {"id": "ol-12", "topic": "opening-lines", "question": "“Mr and Mrs Dursley, of number four, Privet Drive, were proud to say that they were perfectly normal, thank you very much.”", "options": ["Matilda", "Harry Potter and the Philosopher's Stone", "A Series of Unfortunate Events", "Coraline"], "answer": 1},
    {"id": "ol-13", "topic": "opening-lines", "question": "“Whether I shall turn out to be the hero of my own life, or whether that station will be held by anybody else, these pages must show.”", "options": ["David Copperfield", "Tom Jones", "Jane Eyre", "Great Expectations"], "answer": 0},
    # --- Pen names -------------------------------------------------------------------
    {"id": "pn-1", "topic": "pen-names", "question": "George Eliot, author of Middlemarch, was the pen name of…", "options": ["Elizabeth Gaskell", "Mary Ann Evans", "Anne Brontë", "Mary Shelley"], "answer": 1},
    {"id": "pn-2", "topic": "pen-names", "question": "Mark Twain's real name was…", "options": ["Samuel Clemens", "William Porter", "Bret Harte", "Henry James"], "answer": 0},
    {"id": "pn-3", "topic": "pen-names", "question": "George Orwell was born…", "options": ["Aldous Huxley", "Evelyn Waugh", "Eric Arthur Blair", "Eric Ambler"], "answer": 2},
    {"id": "pn-4", "topic": "pen-names", "question": "Lewis Carroll, author of Alice's Adventures in Wonderland, was really…", "options": ["Edward Lear", "Charles Kingsley", "George MacDonald", "Charles Lutwidge Dodgson"], "answer": 3},
    {"id": "pn-5", "topic": "pen-names", "question": "Charlotte Brontë first published Jane Eyre under the name…", "options": ["Currer Bell", "Ellis Bell", "Acton Bell", "George Sand"], "answer": 0},
    {"id": "pn-6", "topic": "pen-names", "question": "Dr. Seuss was the pen name of…", "options": ["Maurice Sendak", "Theodor Geisel", "Shel Silverstein", "Roald Dahl"], "answer": 1},
    {"id": "pn-7", "topic": "pen-names", "question": "Which writer published crime novels as Robert Galbraith?", "options": ["Agatha Christie", "P. D. James", "J. K. Rowling", "Ruth Rendell"], "answer": 2},
    {"id": "pn-8", "topic": "pen-names", "question": "Which author also wrote as Richard Bachman?", "options": ["Dean Koontz", "Stephen King", "Peter Straub", "Clive Barker"], "answer": 1},
    {"id": "pn-9", "topic": "pen-names", "question": "Agatha Christie wrote romance novels under the name…", "options": ["Mary Westmacott", "Dorothy L. Sayers", "Josephine Tey", "Ngaio Marsh"], "answer": 0},
    {"id": "pn-10", "topic": "pen-names", "question": "Lemony Snicket is the pen name of…", "options": ["Neil Gaiman", "Eoin Colfer", "Philip Pullman", "Daniel Handler"], "answer": 3},
    {"id": "pn-11", "topic": "pen-names", "question": "O. Henry's real name was…", "options": ["William Sydney Porter", "Ambrose Bierce", "Washington Irving", "Jack London"], "answer": 0},
    {"id": "pn-12", "topic": "pen-names", "question": "Voltaire was the pen name of…", "options": ["Jean-Jacques Rousseau", "Denis Diderot", "François-Marie Arouet", "Montesquieu"], "answer": 2},
    {"id": "pn-13", "topic": "pen-names", "question": "Isak Dinesen, author of Out of Africa, was really…", "options": ["Selma Lagerlöf", "Karen Blixen", "Sigrid Undset", "Astrid Lindgren"], "answer": 1},
    # --- Fantasy & dragons ---------------------------------------------------------------
    {"id": "fa-1", "topic": "fantasy", "question": "In The Hobbit, what is the name of the dragon guarding the Lonely Mountain?", "options": ["Glaurung", "Ancalagon", "Smaug", "Scatha"], "answer": 2},
    {"id": "fa-2", "topic": "fantasy", "question": "Who wrote A Wizard of Earthsea?", "options": ["Ursula K. Le Guin", "Anne McCaffrey", "Marion Zimmer Bradley", "Robin Hobb"], "answer": 0},
    {"id": "fa-3", "topic": "fantasy", "question": "Where must the One Ring be destroyed?", "options": ["Rivendell", "Minas Tirith", "The Grey Havens", "Mount Doom"], "answer": 3},
    {"id": "fa-4", "topic": "fantasy", "question": "What is the name of Frodo's loyal gardener and companion?", "options": ["Meriadoc Brandybuck", "Samwise Gamgee", "Peregrin Took", "Fredegar Bolger"], "answer": 1},
    {"id": "fa-5", "topic": "fantasy", "question": "In The Lion, the Witch and the Wardrobe, the children reach Narnia through…", "options": ["A painting", "A pool", "A wardrobe", "A ring"], "answer": 2},
    {"id": "fa-6", "topic": "fantasy", "question": "Who wrote A Game of Thrones?", "options": ["Robert Jordan", "George R. R. Martin", "Brandon Sanderson", "Joe Abercrombie"], "answer": 1},
    {"id": "fa-7", "topic": "fantasy", "question": "Eragon's dragon is named…", "options": ["Saphira", "Temeraire", "Ramoth", "Toothless"], "answer": 0},
    {"id": "fa-8", "topic": "fantasy", "question": "Who created the Discworld series?", "options": ["Douglas Adams", "Neil Gaiman", "Terry Brooks", "Terry Pratchett"], "answer": 3},
    {"id": "fa-9", "topic": "fantasy", "question": "In His Dark Materials, what is the name of Lyra's dæmon?", "options": ["Stelmaria", "Pantalaimon", "Kirjava", "Hester"], "answer": 1},
    {"id": "fa-10", "topic": "fantasy", "question": "Which Hogwarts house has a badger as its emblem?", "options": ["Gryffindor", "Ravenclaw", "Hufflepuff", "Slytherin"], "answer": 2},
    {"id": "fa-11", "topic": "fantasy", "question": "Who wrote Peter Pan, the boy who wouldn't grow up?", "options": ["Kenneth Grahame", "Lewis Carroll", "A. A. Milne", "J. M. Barrie"], "answer": 3},
    {"id": "fa-12", "topic": "fantasy", "question": "Who narrates his own life story in The Name of the Wind?", "options": ["Kvothe", "Vin", "Rand al'Thor", "Locke Lamora"], "answer": 0},
    # --- Classics & their authors -----------------------------------------------------------
    {"id": "cl-1", "topic": "classics", "question": "Who wrote Frankenstein?", "options": ["Mary Shelley", "Ann Radcliffe", "Jane Austen", "Bram Stoker"], "answer": 0},
    {"id": "cl-2", "topic": "classics", "question": "Who is the captain of the Pequod in Moby-Dick?", "options": ["Captain Nemo", "Captain Ahab", "Captain Hook", "Captain Flint"], "answer": 1},
    {"id": "cl-3", "topic": "classics", "question": "Who wrote Wuthering Heights?", "options": ["Charlotte Brontë", "Anne Brontë", "Emily Brontë", "George Eliot"], "answer": 2},
    {"id": "cl-4", "topic": "classics", "question": "Who narrates The Great Gatsby?", "options": ["Tom Buchanan", "Jay Gatsby", "Jordan Baker", "Nick Carraway"], "answer": 3},
    {"id": "cl-5", "topic": "classics", "question": "Atticus Finch is a lawyer in which novel?", "options": ["To Kill a Mockingbird", "A Time to Kill", "Of Mice and Men", "The Grapes of Wrath"], "answer": 0},
    {"id": "cl-6", "topic": "classics", "question": "Who wrote Beloved?", "options": ["Alice Walker", "Toni Morrison", "Zora Neale Hurston", "Maya Angelou"], "answer": 1},
    {"id": "cl-7", "topic": "classics", "question": "Who wrote Don Quixote?", "options": ["Lope de Vega", "Dante Alighieri", "Miguel de Cervantes", "Giovanni Boccaccio"], "answer": 2},
    {"id": "cl-8", "topic": "classics", "question": "In Pride and Prejudice, what is the name of Mr Darcy's estate?", "options": ["Netherfield", "Rosings", "Longbourn", "Pemberley"], "answer": 3},
    {"id": "cl-9", "topic": "classics", "question": "Holden Caulfield is the narrator of…", "options": ["The Catcher in the Rye", "A Separate Peace", "On the Road", "The Bell Jar"], "answer": 0},
    {"id": "cl-10", "topic": "classics", "question": "Who wrote War and Peace?", "options": ["Fyodor Dostoevsky", "Leo Tolstoy", "Ivan Turgenev", "Anton Chekhov"], "answer": 1},
    {"id": "cl-11", "topic": "classics", "question": "Who wrote The Picture of Dorian Gray?", "options": ["Henry James", "Bram Stoker", "Oscar Wilde", "Robert Louis Stevenson"], "answer": 2},
    {"id": "cl-12", "topic": "classics", "question": "Who wrote Jane Eyre?", "options": ["Emily Brontë", "Mary Ann Evans", "Elizabeth Gaskell", "Charlotte Brontë"], "answer": 3},
]
